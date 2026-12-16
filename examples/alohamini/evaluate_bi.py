#!/usr/bin/env python3

import argparse
import inspect
import json
import logging
import math
import re
import signal
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import lerobot.robots.alohamini  # noqa: F401 — registers alohamini_client robot type
from lerobot.configs.policies import PreTrainedConfig
from lerobot.datasets import aggregate_pipeline_dataset_features, create_initial_features
from lerobot.datasets.lerobot_dataset import LeRobotDataset
from lerobot.policies import get_policy_class, make_pre_post_processors
from lerobot.policies.rtc.configuration_rtc import RTCConfig
from lerobot.processor import make_default_processors
from lerobot.robots.alohamini import AlohaMiniClient, AlohaMiniClientConfig
from lerobot.rollout.inference.factory import (
    RTCInferenceConfig,
    SyncInferenceConfig,
    create_inference_engine,
)
from lerobot.rollout.robot_wrapper import ThreadSafeRobot
from lerobot.utils.action_interpolator import ActionInterpolator
from lerobot.utils.constants import ACTION, OBS_STR
from lerobot.utils.device_utils import auto_select_torch_device
from lerobot.utils.feature_utils import build_dataset_frame, combine_feature_dicts, hw_to_dataset_features
from lerobot.utils.robot_utils import precise_sleep
from lerobot.utils.utils import log_say

try:
    from .eval_control import EvalOutcomes, PanelControl, emit
    from .evaluation_safety import EngageRamp, EvaluationSafetyGuard, HomeMove, hold_action, stop_inference
except ImportError:
    from eval_control import EvalOutcomes, PanelControl, emit
    from evaluation_safety import EngageRamp, EvaluationSafetyGuard, HomeMove, hold_action, stop_inference


def parse_bool(value: str | bool) -> bool:
    if isinstance(value, bool):
        return value

    value = value.lower()
    if value == "true":
        return True
    if value == "false":
        return False
    raise argparse.ArgumentTypeError("Expected true or false.")


@contextmanager
def defer_interrupt():
    """Finish writing an episode before honoring Ctrl+C, so stopping never leaves it half-saved."""
    interrupted = []
    previous = signal.signal(signal.SIGINT, lambda *_: interrupted.append(True))
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
    if interrupted:
        raise KeyboardInterrupt


def apply_action_overrides(
    policy_cfg, n_action_steps: int | None, temporal_ensemble_coeff: float | None
) -> None:
    """Make the policy re-plan more (or less) often without retraining.

    A chunking policy predicts ``chunk_size`` (diffusion: ``horizon``) actions per call and
    executes ``n_action_steps`` of them before calling the model again. The chunk length is
    fixed by the trained weights; how much of it is executed is an inference-time choice.
    """
    if temporal_ensemble_coeff is not None:
        if not hasattr(policy_cfg, "temporal_ensemble_coeff"):
            raise ValueError(f"Temporal ensembling is only supported by ACT, not '{policy_cfg.type}'.")
        policy_cfg.temporal_ensemble_coeff = temporal_ensemble_coeff
        n_action_steps = 1  # ACT ensembles a fresh chunk on every control step.
    if n_action_steps is None:
        return
    if not hasattr(policy_cfg, "n_action_steps"):
        raise ValueError(f"Policy type '{policy_cfg.type}' has no n_action_steps to override.")
    if hasattr(policy_cfg, "chunk_size"):
        limit = policy_cfg.chunk_size
    elif hasattr(policy_cfg, "horizon"):
        limit = policy_cfg.horizon - getattr(policy_cfg, "n_obs_steps", 1) + 1
    else:
        limit = None
    if n_action_steps < 1 or (limit is not None and n_action_steps > limit):
        raise ValueError(f"--policy.n_action_steps must be between 1 and {limit} for this checkpoint.")
    policy_cfg.n_action_steps = n_action_steps


HOME_TIMEOUT_S = 20.0
STANDBY_NAME = re.compile(r"^[a-z0-9_]{1,40}$")


def parse_standby_policies(text: str) -> list[dict]:
    """--eval.standby_policies: a JSON list of {"name", "path", "task", "episode_time_s"?}."""
    try:
        specs = json.loads(text)
    except ValueError as e:
        raise ValueError(f"--eval.standby_policies is not valid JSON: {e}") from None
    if not isinstance(specs, list) or not specs:
        raise ValueError("--eval.standby_policies must be a non-empty JSON list")
    seen = set()
    parsed = []
    for spec in specs:
        if not isinstance(spec, dict):
            raise ValueError("Each standby policy must be an object")
        name, path = spec.get("name"), spec.get("path")
        if not isinstance(name, str) or not STANDBY_NAME.match(name) or name in seen:
            raise ValueError(f"Standby policy names must be unique and match [a-z0-9_]{{1,40}}: {name!r}")
        if not isinstance(path, str) or not path:
            raise ValueError(f"Standby policy {name} needs a path")
        episode_time = spec.get("episode_time_s")
        if episode_time is not None and (not isinstance(episode_time, (int, float)) or episode_time <= 0):
            raise ValueError(f"Standby policy {name}: episode_time_s must be positive")
        seen.add(name)
        parsed.append({"name": name, "path": path, "task": str(spec.get("task") or "robot task"),
                       "episode_time_s": episode_time})  # fmt: skip
    return parsed


def select_cameras(available, configs, selection: str | None):
    """Use the union of ACT views for standby, keeping all views for other policy types."""
    required = {
        key.removeprefix("observation.images.")
        for cfg in configs if cfg.type == "act"
        for key in cfg.image_features
    }
    if selection is None:
        names = required if required and all(cfg.type == "act" for cfg in configs) else set(available)
    else:
        requested = [name.strip() for name in selection.split(",")]
        names = set(requested)
        if "" in names or len(names) != len(requested):
            raise ValueError("--robot.cameras expects unique, non-empty camera names")
    unknown = (names | required) - available.keys()
    if unknown:
        raise ValueError(f"Unknown cameras: {sorted(unknown)}. Available: {', '.join(available)}")
    if missing := required - names:
        raise ValueError(f"Missing cameras required by ACT: {', '.join(sorted(missing))}")
    return {name: camera for name, camera in available.items() if name in names}


def load_policy(path: str, args, device: str):
    """Load one checkpoint onto the device; returns (config, policy, inference config)."""
    policy_cfg = PreTrainedConfig.from_pretrained(path)
    policy_cfg.pretrained_path = path
    apply_action_overrides(policy_cfg, args.n_action_steps, args.temporal_ensemble_coeff)
    policy_class = get_policy_class(policy_cfg.type)
    policy = policy_class.from_pretrained(path, config=policy_cfg)

    # === Inference engine config (needs to be set up before .to(device)/.eval(), mirroring
    # lerobot.rollout.context.build_rollout_context) ===
    if args.inference_type == "rtc":
        predict_chunk_params = inspect.signature(policy_class.predict_action_chunk).parameters
        accepts_rtc_kwargs = {"inference_delay", "prev_chunk_left_over"}.issubset(
            predict_chunk_params
        ) or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in predict_chunk_params.values())
        if not accepts_rtc_kwargs:
            raise ValueError(
                f"Policy type '{policy_cfg.type}' does not support RTC inference: "
                f"predict_action_chunk() has no inference_delay/prev_chunk_left_over/**kwargs. "
                f"RTC is only supported by VLA-style policies (pi0, pi05, pi0_fast, smolvla, evo1, "
                f"molmoact2). Use --inference.type=sync instead."
            )
        rtc_config = RTCConfig(
            execution_horizon=args.rtc_execution_horizon,
            max_guidance_weight=args.rtc_max_guidance_weight,
        )
        policy.config.rtc_config = rtc_config
        if hasattr(policy, "init_rtc_processor"):
            policy.init_rtc_processor()
        inference_cfg = RTCInferenceConfig(rtc=rtc_config, queue_threshold=args.rtc_queue_threshold)
    else:
        inference_cfg = SyncInferenceConfig()

    policy = policy.to(device)
    policy.eval()
    return policy_cfg, policy, inference_cfg


def stop_all(engines) -> None:
    """Stop every engine, even if one of them fails, then report the first failure."""
    error = None
    for engine in engines:
        try:
            engine.stop()
        except Exception as e:  # noqa: BLE001
            error = error or e
    if error is not None:
        raise error


def main():
    parser = argparse.ArgumentParser(description="Evaluate AlohaMini robot with a pretrained policy")
    parser.add_argument("--eval.n_episodes", "--num_episodes", dest="num_episodes", type=int, default=2)
    parser.add_argument("--fps", type=int, default=30)
    parser.add_argument("--eval.episode_time_s", "--episode_time", dest="episode_time", type=int, default=60)
    parser.add_argument(
        "--eval.reset_time_s",
        "--reset_time",
        dest="reset_time",
        type=float,
        default=10.0,
        help="Reset duration between evaluation episodes in seconds.",
    )
    parser.add_argument(
        "--dataset.single_task",
        "--task_description",
        dest="task_description",
        type=str,
        default="robot task",
    )
    parser.add_argument("--policy.path", "--hf_model_id", dest="policy_path", type=str, default="")
    parser.add_argument("--dataset.repo_id", "--hf_dataset_id", dest="dataset_repo_id", type=str, default="")
    parser.add_argument(
        "--dataset.record",
        dest="record",
        type=parse_bool,
        nargs="?",
        const=True,
        default=True,
        help="Save evaluation episodes as a dataset. false runs the policy without recording.",
    )
    parser.add_argument(
        "--eval.continuous",
        dest="continuous",
        type=parse_bool,
        nargs="?",
        const=True,
        default=False,
        help="Run until stopped (Ctrl+C) instead of --eval.n_episodes. Without recording the policy runs "
        "as one uninterrupted episode; with recording, episodes of --eval.episode_time_s are saved "
        "back to back with no reset wait.",
    )
    parser.add_argument(
        "--eval.panel_control",
        dest="panel_control",
        type=parse_bool,
        nargs="?",
        const=True,
        default=False,
        help="Read episode commands (success, fail, end, discard, start) from stdin, one per line, "
        "and print [EVAL:event] JSON progress lines. Used by the panel.",
    )
    parser.add_argument(
        "--eval.wait_for_start",
        dest="wait_for_start",
        type=parse_bool,
        nargs="?",
        const=True,
        default=False,
        help="Between episodes, wait for a start command instead of --eval.reset_time_s "
        "(requires --eval.panel_control).",
    )
    parser.add_argument(
        "--eval.standby_policies",
        dest="standby_policies",
        type=str,
        default="",
        help='Standby mode (instead of --policy.path): JSON list of {"name", "path", "task", '
        '"episode_time_s"}. All policies are loaded and the robot connected up front; then each '
        '"start <name>" command runs one episode with that policy and returns to waiting, until '
        "stopped. Requires --eval.panel_control; implies --eval.continuous and --eval.wait_for_start.",
    )
    parser.add_argument(
        "--output_dir",
        dest="output_dir",
        type=str,
        default="",
        help="Write eval_info.json with per-episode success/fail verdicts here.",
    )
    parser.add_argument(
        "--policy.n_action_steps",
        dest="n_action_steps",
        type=int,
        default=None,
        help="Actions executed from each predicted chunk before the policy runs again. Lower = more "
        "frequent predictions (fps / n_action_steps per second). Default: the checkpoint's value.",
    )
    parser.add_argument(
        "--policy.temporal_ensemble_coeff",
        dest="temporal_ensemble_coeff",
        type=float,
        default=None,
        help="ACT only: predict every control step and blend overlapping chunks (implies n_action_steps=1).",
    )
    parser.add_argument(
        "--dataset.push_to_hub",
        dest="push_to_hub",
        type=parse_bool,
        nargs="?",
        const=True,
        default=True,
        help="Whether to upload the evaluation dataset to Hugging Face Hub.",
    )
    parser.add_argument(
        "--robot.cameras", dest="cameras",
        help="Comma-separated camera names for evaluation and recording. Defaults to ACT checkpoint views "
        "or all cameras for other policies.",
    )
    parser.add_argument("--robot.remote_ip", "--remote_ip", dest="remote_ip", type=str, default="127.0.0.1")
    parser.add_argument("--robot.id", "--robot_id", dest="robot_id", type=str, default="my_alohamini")
    parser.add_argument(
        "--robot.robot_model",
        "--robot_model",
        dest="robot_model",
        type=str,
        default="alohamini1",
        choices=["alohamini1", "alohamini2", "alohamini2pro"],
        help="Must match the robot_model on the Pi host side",
    )
    parser.add_argument(
        "--inference.type",
        "--inference_type",
        dest="inference_type",
        type=str,
        default="sync",
        choices=["sync", "rtc"],
        help="sync: one policy call per control tick. rtc: async background inference "
        "(only for policies whose predict_action_chunk supports inference_delay/prev_chunk_left_over, "
        "e.g. pi0/pi05/pi0_fast/smolvla/evo1/molmoact2 — not act/diffusion/vqbet).",
    )
    parser.add_argument(
        "--inference.rtc.execution_horizon",
        dest="rtc_execution_horizon",
        type=int,
        default=10,
        help="RTC only: number of steps re-generated per inference call.",
    )
    parser.add_argument(
        "--inference.rtc.max_guidance_weight",
        dest="rtc_max_guidance_weight",
        type=float,
        default=10.0,
        help="RTC only: max guidance weight for prefix inpainting.",
    )
    parser.add_argument(
        "--inference.rtc.queue_threshold",
        dest="rtc_queue_threshold",
        type=int,
        default=30,
        help="RTC only: trigger a new inference call once the action queue drops to this size.",
    )
    parser.add_argument(
        "--engage_ramp_speed",
        dest="engage_ramp_speed",
        type=float,
        default=30.0,
        help="At episode start and after a safety restart, move the arms from their current pose to the "
        "policy's targets at most this fast (joint units per second) so the Host engage gate opens "
        "instead of leaving the arms limp. 0 disables the ramp.",
    )
    parser.add_argument(
        "--interpolation_multiplier",
        dest="interpolation_multiplier",
        type=int,
        default=1,
        help="Send N interpolated actions per policy action for a smoother, higher-rate control loop "
        "(1 = disabled).",
    )
    args = parser.parse_args()
    if args.reset_time < 0:
        parser.error("--eval.reset_time_s must be non-negative")
    if args.record and not args.dataset_repo_id:
        parser.error("--dataset.repo_id is required unless --dataset.record=false")
    if args.wait_for_start and not args.panel_control:
        parser.error("--eval.wait_for_start needs --eval.panel_control to receive the start command")
    standby = None
    if args.standby_policies:
        try:
            standby = parse_standby_policies(args.standby_policies)
        except ValueError as e:
            parser.error(str(e))
        if not args.panel_control:
            parser.error("--eval.standby_policies needs --eval.panel_control to receive start commands")
        if args.inference_type != "sync":
            parser.error("--eval.standby_policies supports --inference.type=sync only")
        args.continuous = True
        args.wait_for_start = True
    elif not args.policy_path:
        parser.error("--policy.path is required (or --eval.standby_policies)")

    device = str(auto_select_torch_device())

    # === Policies (standby mode loads several; each episode runs one of them) ===
    specs = standby or [
        {"name": "", "path": args.policy_path, "task": args.task_description, "episode_time_s": None}
    ]
    loaded = [(spec, *load_policy(spec["path"], args, device)) for spec in specs]
    policy_cfg = loaded[0][1]

    # === Robot ===
    robot_config = AlohaMiniClientConfig(
        remote_ip=args.remote_ip, id=args.robot_id, robot_model=args.robot_model
    )
    try:
        robot_config.cameras = select_cameras(robot_config.cameras, [item[1] for item in loaded], args.cameras)
    except ValueError as exc:
        parser.error(str(exc))
    print(f"[EVAL] Cameras: {', '.join(robot_config.cameras)}", flush=True)
    robot = AlohaMiniClient(robot_config)
    robot.connect()
    robot_wrapper = ThreadSafeRobot(robot)

    # === Processors ===
    teleop_action_processor, robot_action_processor, robot_observation_processor = make_default_processors()

    # === Dataset features ===
    # Use all observation features (pos + base vel/height) to match what record_bi.py records.
    observation_features_hw = robot.observation_features
    action_features_hw = robot.action_features

    action_dataset_features = aggregate_pipeline_dataset_features(
        pipeline=teleop_action_processor,
        initial_features=create_initial_features(action=action_features_hw),
        use_videos=True,
    )
    observation_dataset_features = aggregate_pipeline_dataset_features(
        pipeline=robot_observation_processor,
        initial_features=create_initial_features(observation=observation_features_hw),
        use_videos=True,
    )
    dataset_features = combine_feature_dicts(action_dataset_features, observation_dataset_features)
    hw_features = hw_to_dataset_features(observation_features_hw, "observation")
    ordered_action_keys = list(action_features_hw.keys())

    # === Dataset ===
    dataset = None
    if args.record:
        dataset = LeRobotDataset.create(
            repo_id=args.dataset_repo_id,
            fps=args.fps,
            features=dataset_features,
            robot_type=robot.name,
            use_videos=True,
            image_writer_threads=4,
        )

    # === Policy processors (need dataset stats) and one inference engine per policy ===
    policies = {}
    for spec, cfg, policy, inference_cfg in loaded:
        preprocessor, postprocessor = make_pre_post_processors(
            policy_cfg=cfg,
            pretrained_path=spec["path"],
            dataset_stats=dataset.meta.stats if dataset is not None else None,
            preprocessor_overrides={"device_processor": {"device": device}},
        )
        # Standby checkpoints can require different views of the same robot.
        policy_features = dataset_features
        if cfg.type == "act" and cfg.image_features:
            views = cfg.image_features
            policy_features = {
                key: feature for key, feature in dataset_features.items()
                if not key.startswith("observation.images.") or key in views
            }
        engine = create_inference_engine(
            inference_cfg,
            policy=policy,
            preprocessor=preprocessor,
            postprocessor=postprocessor,
            robot_wrapper=robot_wrapper,
            hw_features=hw_features,
            dataset_features=policy_features,
            ordered_action_keys=ordered_action_keys,
            task=spec["task"],
            fps=float(args.fps),
            device=device,
        )
        policies[spec["name"]] = {
            "engine": engine,
            "features": policy_features,
            "task": spec["task"],
            "episode_time_s": spec["episode_time_s"],
        }
    all_engines = [p["engine"] for p in policies.values()]
    current = specs[0]["name"]
    engine = policies[current]["engine"]
    if standby is not None:
        print(f"[EVAL] Standby: loaded {', '.join(policies)}; waiting for start <name>", flush=True)

    # init_rerun(session_name="alohamini_evaluate")
    steps = getattr(policy_cfg, "n_action_steps", None)
    if args.inference_type == "sync" and isinstance(steps, int) and steps > 0:
        ensemble = getattr(policy_cfg, "temporal_ensemble_coeff", None)
        print(
            f"[EVAL] Policy predicts every {steps} step(s) = {args.fps / steps:.2f} Hz"
            + (f" (temporal ensembling {ensemble})" if ensemble is not None else ""),
            flush=True,
        )
    elif args.inference_type == "rtc":
        print(
            f"[EVAL] RTC: new chunk of {getattr(policy_cfg, 'chunk_size', '?')} requested once "
            f"{args.rtc_queue_threshold} queued actions remain (execution horizon {args.rtc_execution_horizon})",
            flush=True,
        )
    print(
        "[EVAL] Mode: "
        + ("run until stopped" if args.continuous else f"{args.num_episodes} episode(s)")
        + (f", recording to {args.dataset_repo_id}" if dataset is not None else ", not recording"),
        flush=True,
    )
    log_say("Starting evaluation")

    interpolator = ActionInterpolator(multiplier=args.interpolation_multiplier)
    control_interval = interpolator.get_control_interval(args.fps)
    recorded = 0
    # Continuous without recording never needs an episode boundary unless the panel ends one.
    default_episode_time = (
        math.inf if args.continuous and dataset is None and standby is None else args.episode_time
    )
    safety_guard = EvaluationSafetyGuard()
    engage_ramp = EngageRamp(max_step=args.engage_ramp_speed / (args.fps * args.interpolation_multiplier))
    control = PanelControl(sys.stdin if args.panel_control else None)
    outcome_paths = [Path(args.output_dir) / "eval_info.json"] if args.output_dir else []
    if dataset is not None:
        outcome_paths.append(Path(dataset.root) / "meta" / "eval_outcomes.json")
    outcomes = EvalOutcomes(outcome_paths)
    total = None if args.continuous else args.num_episodes

    def event(name: str, **fields) -> None:
        if args.panel_control:
            emit(name, total=total, **outcomes.counts(), **fields)

    # Standby: the pose the arms were in when the job started (staff arm the robot with the arms at rest).
    # "home" brings them back there, e.g. so the shop assistant can retry a failed pick.
    home_pose = None
    if standby is not None:
        home_pose = {k: float(v) for k, v in robot.get_observation().items() if k.endswith(".pos")}
        print(f"[EVAL] Home pose saved ({len(home_pose)} joints)", flush=True)
    home_step = (args.engage_ramp_speed if args.engage_ramp_speed > 0 else 30.0) / (
        args.fps * args.interpolation_multiplier
    )

    def reset_environment(next_episode: int) -> str:
        """Wait for manual scene reset (timed, or until the panel says start) while draining observations.

        Returns the policy for the next episode: in standby mode the one named by "start <name>".
        """
        selected = current
        if args.reset_time == 0 and not args.wait_for_start:
            return selected

        deadline = None if args.wait_for_start else time.monotonic() + args.reset_time
        label = f"{next_episode}/{total}" if total else f"{next_episode}"
        event(
            "waiting",
            episode=next_episode,
            until=None if deadline is None else time.time() + args.reset_time,
            **({"policies": list(policies)} if standby is not None else {}),
        )
        if deadline is None:
            print(f"[RESET] Prepare evaluation episode {label}, then press Start in the panel", flush=True)
        last_remaining = None
        homing = None
        home_deadline = 0.0
        home_reported = False
        while True:
            command = control.poll()
            if command == "home":
                if home_pose:
                    homing, home_reported = HomeMove(home_pose, home_step), False
                    home_deadline = time.monotonic() + HOME_TIMEOUT_S
                    print("[EVAL] Moving the arms home", flush=True)
                    event("homing")
                else:
                    print("[EVAL] Ignoring 'home': no home pose (standby mode only)", flush=True)
            if command and command.split()[0] == "start":
                name = command.partition(" ")[2]
                if standby is None:
                    break
                if name in policies or (not name and len(policies) == 1):
                    selected = name or current
                    break
                print(f"[EVAL] Ignoring {command!r}: choose one of {', '.join(policies)}", flush=True)
                continue
            if command in ("success", "fail") and outcomes.relabel(command):
                print(f"[EVAL] Episode {outcomes.counts()['done']} marked {command}", flush=True)
                event("outcome", episode=outcomes.counts()["done"], outcome=command)
            if deadline is not None:
                remaining = max(0, math.ceil(deadline - time.monotonic()))
                if remaining != last_remaining:
                    print(
                        f"\r[RESET] Prepare evaluation episode {label}: {remaining}s remaining",
                        end="",
                        flush=True,
                    )
                    last_remaining = remaining
                if remaining == 0:
                    break

            # Keep consuming observations during reset so the next episode starts
            # from a fresh remote frame rather than one cached before the reset.
            observation = robot.get_observation()
            if homing is not None:
                observation, reason = safety_guard.check_observation(robot, observation)
                if reason:
                    homing = None
                    print(f"[EVAL] Homing stopped: {reason}", flush=True)
                    event("homed", ok=False, reason=reason)
                else:
                    robot.send_action(homing.step(observation))
                    if not home_reported and homing.arrived(observation):
                        home_reported = True
                        print("[EVAL] Arms are home", flush=True)
                        event("homed", ok=True, error=round(homing.error(observation), 1))
                    elif not home_reported and time.monotonic() > home_deadline:
                        error = round(homing.error(observation), 1)
                        homing = None
                        robot.send_action(hold_action(observation))
                        print(
                            f"[EVAL] Arms did not get home in {HOME_TIMEOUT_S:.0f} s (off by {error})",
                            flush=True,
                        )
                        event(
                            "homed",
                            ok=False,
                            reason=f"did not get home in {HOME_TIMEOUT_S:.0f} s",
                            error=error,
                        )
            sleep_t = (
                control_interval
                if deadline is None
                else min(control_interval, max(0.0, deadline - time.monotonic()))
            )
            if sleep_t > 0:
                precise_sleep(sleep_t)
        if deadline is not None:
            print(flush=True)
        return selected

    try:
        while args.continuous or recorded < args.num_episodes:
            if standby is not None:
                chosen = reset_environment(recorded + 1)
                if policies[chosen]["engine"] is not engine:
                    stop_inference(engine)
                current = chosen
                engine = policies[current]["engine"]
                print(f"[EVAL] Running {current}", flush=True)
            task = policies[current]["task"]
            episode_time = policies[current]["episode_time_s"] or default_episode_time
            log_say(f"Eval episode {recorded + 1}" + (f" of {total}" if total else ""))
            stop_inference(engine)
            engine.reset()
            engine.start()
            interpolator.reset()
            engage_ramp.reset()
            engine.resume()
            start = time.perf_counter()
            restart_pending = False
            episode_frames = 0
            ended_by = "timeout"
            event(
                "episode_start",
                episode=recorded + 1,
                cap=None if math.isinf(episode_time) else episode_time,
                **({"policy": current} if standby is not None else {}),
            )

            while (time.perf_counter() - start) < episode_time:
                loop_start = time.perf_counter()
                if (command := control.poll()) in ("success", "fail", "end", "discard"):
                    ended_by = command
                    break

                obs_raw = robot.get_observation()
                previous_context = safety_guard.context
                obs_raw, reason = safety_guard.check_observation(robot, obs_raw)
                if reason:
                    if not restart_pending:
                        logging.warning("%s；等待新反馈，暂不发送动作。", reason)
                        engine.pause()
                        interpolator.reset()
                        engage_ramp.reset()
                        restart_pending = True
                    precise_sleep(control_interval)
                    continue
                if restart_pending or (
                    previous_context[0] is not None and safety_guard.context != previous_context
                ):
                    stop_inference(engine)
                    engine.reset()
                    interpolator.reset()
                    engage_ramp.reset()
                    engine.start()
                    engine.resume()
                    restart_pending = False
                inference_context = safety_guard.context
                obs_processed = robot_observation_processor(obs_raw)
                if interpolator.needs_new_action():
                    engine.notify_observation(obs_processed)
                obs_frame = build_dataset_frame(policies[current]["features"], obs_processed, prefix=OBS_STR)

                inference_started = time.perf_counter()
                if interpolator.needs_new_action():
                    action_tensor = engine.get_action(obs_frame)
                    if action_tensor is not None:
                        if action_tensor.ndim != 1 or action_tensor.numel() != len(ordered_action_keys):
                            raise ValueError("Policy action shape does not match the robot actuator schema")
                        interpolator.add(action_tensor.cpu())

                obs_raw, reason = safety_guard.check_observation(
                    robot,
                    obs_raw,
                    refresh=time.perf_counter() - inference_started >= control_interval,
                )
                if reason or safety_guard.context != inference_context:
                    # Discard predictions across joint protection or prolonged feedback loss.
                    engine.pause()
                    interpolator.reset()
                    engage_ramp.reset()
                    restart_pending = True
                    precise_sleep(control_interval)
                    continue
                obs_processed = robot_observation_processor(obs_raw)
                obs_frame = build_dataset_frame(dataset_features, obs_processed, prefix=OBS_STR)
                interp_action = interpolator.get()
                if interp_action is not None:
                    action_dict = {k: interp_action[i].item() for i, k in enumerate(ordered_action_keys)}
                    action_dict = engage_ramp.apply(action_dict, obs_raw)
                    sent = robot.send_action(robot_action_processor((action_dict, obs_raw)))
                    if sent and robot.observation_updated and dataset is not None:
                        action_frame = build_dataset_frame(dataset_features, action_dict, prefix=ACTION)
                        dataset.add_frame({**obs_frame, **action_frame, "task": task})
                        episode_frames += 1

                dt = time.perf_counter() - loop_start
                if (sleep_t := control_interval - dt) > 0:
                    precise_sleep(sleep_t)

            engine.pause()
            duration = time.perf_counter() - start
            if ended_by == "discard":
                if dataset is not None:
                    dataset.clear_episode_buffer()
                print(f"[EVAL] Discarded episode {recorded + 1}; it will be run again", flush=True)
                event("discarded", episode=recorded + 1)
            else:
                dataset_index = None
                if dataset is None:
                    pass
                elif episode_frames:
                    dataset_index = dataset.meta.total_episodes
                    with defer_interrupt():
                        dataset.save_episode()
                    print(f"[EVAL] Saved episode {recorded + 1} ({episode_frames} frames)", flush=True)
                else:
                    logging.warning("No evaluation frames collected; skipping empty episode.")
                outcome = ended_by if ended_by in ("success", "fail") else None
                outcomes.add(outcome=outcome, frames=episode_frames, duration_s=duration,
                             ended_by=ended_by, dataset_index=dataset_index)  # fmt: skip
                if outcome:
                    print(f"[EVAL] Episode {recorded + 1} marked {outcome}", flush=True)
                recorded += 1
                event("episode_end", episode=recorded, outcome=outcome, frames=episode_frames,
                      duration_s=round(duration, 1), saved=dataset_index is not None)  # fmt: skip
            more = args.continuous or recorded < args.num_episodes
            # Continuous runs go back to back unless the operator wants to set up each episode.
            # (Standby waits at the top of the loop, where the next policy is chosen.)
            if more and standby is None and (args.wait_for_start or not args.continuous):
                reset_environment(recorded + 1)
    finally:
        # A second Ctrl+C from the panel's stop escalation must not cut the hold/save below short.
        previous_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            engine.pause()
            try:
                robot.send_action(hold_action(robot.last_remote_state))
            finally:
                try:
                    stop_all(all_engines)
                finally:
                    try:
                        if dataset is not None and dataset.has_pending_frames():
                            dataset.save_episode()
                    finally:
                        try:
                            if dataset is not None:
                                dataset.finalize()
                        finally:
                            robot.disconnect()
        finally:
            signal.signal(signal.SIGINT, previous_sigint)
    counts = outcomes.counts()
    if counts["success"] + counts["fail"]:
        rate = 100 * counts["success"] / (counts["success"] + counts["fail"])
        print(
            f"[EVAL] {counts['success']} success / {counts['fail']} fail of {counts['done']} episodes "
            f"({rate:.0f}% of judged)",
            flush=True,
        )
    log_say("Evaluation complete")
    if args.push_to_hub and dataset is not None:
        dataset.push_to_hub()


if __name__ == "__main__":
    main()
