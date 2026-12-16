"""Validated GPU job specifications shared by the panel and GPU agent.

Commands are argument lists, never shell scripts. All output paths belong to the
agent; a panel cannot overwrite an existing training run by choosing its name.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from config import PYTHON, REPO_ROOT
from pydantic import BaseModel, ConfigDict, Field, model_validator


class EpisodeCommand(BaseModel):
    """Live evaluation: end the episode with a verdict, discard it, or start the next one."""

    model_config = ConfigDict(extra="forbid")

    # "home": standby jobs move the arms back to the pose they had when the job started.
    command: Literal["success", "fail", "end", "discard", "start", "home"]
    # Standby jobs: which loaded policy runs the episode that "start" begins.
    policy: str | None = Field(default=None, pattern=r"^[a-z0-9_]{1,40}$")

    @model_validator(mode="after")
    def policy_only_with_start(self) -> EpisodeCommand:
        if self.policy and self.command != "start":
            raise ValueError("Only start takes a policy.")
        return self

    def line(self) -> str:
        return f"{self.command} {self.policy}" if self.policy else self.command


class StandbyPolicy(BaseModel):
    """One policy kept loaded by a standby live evaluation (the /kiosk shop assistant uses this)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(pattern=r"^[a-z0-9_]{1,40}$")
    checkpoint: str = Field(min_length=1, max_length=1000)
    task: str = Field(default="robot task", min_length=1, max_length=500)
    episode_time_s: int = Field(default=60, ge=1, le=600)


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: Literal["train", "sim_eval", "robot_eval"]
    name: str = Field(default="run", pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,59}$")
    dataset: str = Field(default="", max_length=200)
    dataset_root: str = Field(default="", max_length=1000)
    policy: Literal["act", "diffusion", "smolvla", "pi0", "pi05"] = "act"
    checkpoint: str = Field(default="", max_length=1000)
    steps: int = Field(default=20000, ge=1, le=10000000)
    batch_size: int = Field(default=8, ge=1, le=4096)
    save_freq: int = Field(default=5000, ge=1, le=10000000)
    num_workers: int = Field(default=4, ge=0, le=64)
    env: Literal["pusht", "aloha", "libero", "metaworld"] = "aloha"
    task: str = Field(default="AlohaInsertion-v0", min_length=1, max_length=500)
    episodes: int = Field(default=10, ge=1, le=10000)
    episode_time_s: int = Field(default=60, ge=1, le=600)
    reset_time_s: int = Field(default=10, ge=0, le=600)
    fps: int = Field(default=30, ge=1, le=60)
    robot_ip: str = Field(default="127.0.0.1", pattern=r"^[A-Za-z0-9][A-Za-z0-9.-]*$")
    robot_model: Literal["alohamini1", "alohamini2", "alohamini2pro"] = "alohamini1"
    robot_ready: bool = False
    cameras: list[Literal["overhead", "chest", "left_wrist", "right_wrist"]] | None = Field(
        default=None, min_length=1, max_length=4
    )
    # Action chunking. chunk_size is fixed by trained weights, so it is only set for new training runs;
    # n_action_steps (actions executed per prediction) can also be lowered at evaluation time.
    chunk_size: int | None = Field(default=None, ge=1, le=1000)
    n_action_steps: int | None = Field(default=None, ge=1, le=1000)
    temporal_ensemble_coeff: float | None = Field(default=None, ge=0, le=1)
    # Live robot only. sync: the control loop calls the policy inline every n_action_steps steps.
    # rtc: background inference (VLA policies such as smolvla/pi0/pi05) requests a new chunk once
    # rtc_queue_threshold actions remain, so the robot keeps moving while the model runs.
    inference: Literal["sync", "rtc"] = "sync"
    rtc_queue_threshold: int | None = Field(default=None, ge=1, le=1000)
    rtc_execution_horizon: int | None = Field(default=None, ge=1, le=1000)
    continuous: bool = False
    record: bool = True
    # Live robot only: between episodes, hold until the operator presses Start instead of a reset timer.
    wait_for_start: bool = False
    # Live robot only: load all these policies and connect once, then run one episode per
    # "start <name>" command until stopped (instead of checkpoint).
    standby_policies: list[StandbyPolicy] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def validate_job(self) -> JobRequest:
        if self.kind == "train" or (self.kind == "robot_eval" and self.record):
            import re

            if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*", self.dataset):
                raise ValueError("Dataset must be a namespace/name (on the GPU server or Hugging Face).")
        if self.standby_policies:
            if self.kind != "robot_eval":
                raise ValueError("Standby policies are only for live robot evaluation.")
            if self.record or self.inference != "sync":
                raise ValueError("Standby evaluation runs without recording and with sync inference.")
            if len({p.name for p in self.standby_policies}) != len(self.standby_policies):
                raise ValueError("Standby policy names must be unique.")
        elif self.kind != "train" and not self.checkpoint:
            raise ValueError("Choose a checkpoint or enter a model repository ID.")
        if self.kind == "robot_eval" and not self.robot_ready:
            raise ValueError("Confirm that the robot workspace is clear and an operator is ready.")
        if self.chunk_size is not None:
            if self.kind != "train" or self.checkpoint:
                raise ValueError(
                    "Chunk size is fixed by the trained model; set it only for new training runs."
                )
            if self.policy == "diffusion":
                raise ValueError(
                    "Diffusion uses a horizon instead of a chunk size; set n_action_steps instead."
                )
            if self.n_action_steps is not None and self.n_action_steps > self.chunk_size:
                raise ValueError("Steps per prediction cannot exceed the chunk size.")
        if self.temporal_ensemble_coeff is not None:
            if self.kind == "train":
                raise ValueError("Temporal ensembling is an evaluation setting.")
            if self.n_action_steps not in (None, 1):
                raise ValueError("Temporal ensembling predicts every step; leave steps per prediction at 1.")
        if self.inference == "rtc":
            if self.kind != "robot_eval":
                raise ValueError("RTC inference is only available for live robot evaluation.")
            if self.n_action_steps is not None or self.temporal_ensemble_coeff is not None:
                raise ValueError("RTC sets its own re-planning; use the queue threshold instead.")
        elif self.rtc_queue_threshold is not None or self.rtc_execution_horizon is not None:
            raise ValueError("RTC options require RTC inference.")
        if self.continuous and self.kind != "robot_eval":
            raise ValueError("Only live robot evaluation can run until stopped.")
        if self.wait_for_start and self.kind != "robot_eval":
            raise ValueError("Only live robot evaluation waits for the operator between episodes.")
        return self


def chunk_args(req: JobRequest) -> list[str]:
    args = [f"--policy.chunk_size={req.chunk_size}"] if req.chunk_size is not None else []
    if req.temporal_ensemble_coeff is not None:
        return args + [
            "--policy.n_action_steps=1",
            f"--policy.temporal_ensemble_coeff={req.temporal_ensemble_coeff}",
        ]
    if req.n_action_steps is not None:
        args.append(f"--policy.n_action_steps={req.n_action_steps}")
    return args


def command(req: JobRequest, output: Path) -> list[str]:
    if req.kind == "train":
        cmd = [PYTHON, "-m", "lerobot.scripts.lerobot_train"]
        cmd += [f"--policy.path={req.checkpoint}" if req.checkpoint else f"--policy.type={req.policy}"]
        cmd += [
            f"--dataset.repo_id={req.dataset}",
            "--policy.device=cuda",
            "--policy.push_to_hub=false",
            f"--steps={req.steps}",
            f"--batch_size={req.batch_size}",
            f"--save_freq={req.save_freq}",
            f"--num_workers={req.num_workers}",
            f"--output_dir={output}",
            f"--job_name={req.name}",
            "--wandb.enable=false",
            "--env_eval_freq=0",
        ]
        if req.dataset_root:
            cmd += [f"--dataset.root={req.dataset_root}"]
        if req.checkpoint == "lerobot/smolvla_base":
            # Match train_vla: AlohaMini's cameras use different names from the base model.
            # SmolVLA accepts the unused camera3; no third recording camera is required.
            rename_map = {
                "observation.images.overhead": "observation.images.camera1",
                "observation.images.chest": "observation.images.camera2",
            }
            cmd.append(f"--rename_map={json.dumps(rename_map)}")
        elif req.checkpoint in ("lerobot/pi0_base", "lerobot/pi05_base"):
            # OpenPI base models expect base/left-wrist/right-wrist cameras. The unused
            # right-wrist slot is padded by the model, so two recording cameras are enough.
            rename_map = {
                "observation.images.overhead": "observation.images.base_0_rgb",
                "observation.images.chest": "observation.images.left_wrist_0_rgb",
            }
            cmd.append(f"--rename_map={json.dumps(rename_map)}")
            # ~3B params: float32 weights + AdamW state alone exceed a 48 GB GPU.
            cmd += ["--policy.dtype=bfloat16", "--policy.gradient_checkpointing=true"]
        return cmd + chunk_args(req)
    if req.kind == "sim_eval":
        return [
            PYTHON,
            "-m",
            "lerobot.scripts.lerobot_eval",
            f"--policy.path={req.checkpoint}",
            "--policy.device=cuda",
            f"--env.type={req.env}",
            f"--env.task={req.task}",
            f"--eval.n_episodes={req.episodes}",
            f"--eval.batch_size={min(req.batch_size, req.episodes)}",
            f"--output_dir={output}",
            *chunk_args(req),
        ]
    camera_args = [f"--robot.cameras={','.join(req.cameras)}"] if req.cameras else []
    if req.standby_policies:
        policies = [
            {"name": p.name, "path": p.checkpoint, "task": p.task, "episode_time_s": p.episode_time_s}
            for p in req.standby_policies
        ]
        return [
            PYTHON,
            str(REPO_ROOT / "examples/alohamini/evaluate_bi.py"),
            f"--eval.standby_policies={json.dumps(policies, ensure_ascii=False)}",
            "--dataset.record=false",
            "--dataset.push_to_hub=false",
            f"--robot.remote_ip={req.robot_ip}",
            f"--robot.robot_model={req.robot_model}",
            f"--fps={req.fps}",
            "--eval.panel_control=true",
            f"--output_dir={output}",
            "--inference.type=sync",
            *camera_args,
            *chunk_args(req),
        ]
    cmd = [
        PYTHON,
        str(REPO_ROOT / "examples/alohamini/evaluate_bi.py"),
        f"--policy.path={req.checkpoint}",
        f"--dataset.record={str(req.record).lower()}",
        "--dataset.push_to_hub=false",
        f"--dataset.single_task={req.task}",
        f"--robot.remote_ip={req.robot_ip}",
        f"--robot.robot_model={req.robot_model}",
        f"--eval.n_episodes={req.episodes}",
        f"--eval.episode_time_s={req.episode_time_s}",
        f"--eval.reset_time_s={req.reset_time_s}",
        f"--fps={req.fps}",
        f"--eval.continuous={str(req.continuous).lower()}",
        "--eval.panel_control=true",
        f"--eval.wait_for_start={str(req.wait_for_start).lower()}",
        f"--output_dir={output}",
        f"--inference.type={req.inference}",
        *camera_args,
        *chunk_args(req),
    ]
    if req.rtc_queue_threshold is not None:
        cmd.append(f"--inference.rtc.queue_threshold={req.rtc_queue_threshold}")
    if req.rtc_execution_horizon is not None:
        cmd.append(f"--inference.rtc.execution_horizon={req.rtc_execution_horizon}")
    if req.record:
        cmd.append(f"--dataset.repo_id={req.dataset}")
    return cmd
