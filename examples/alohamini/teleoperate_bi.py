import argparse
import logging
import os
import threading
import time

from lerobot.robots.alohamini import AlohaMiniClient, AlohaMiniClientConfig
from lerobot.teleoperators.bi_so_leader import BiSOLeader, BiSOLeaderConfig
from lerobot.teleoperators.keyboard.teleop_keyboard import KeyboardTeleop, KeyboardTeleopConfig
from lerobot.teleoperators.so_leader import SOLeaderConfig
from lerobot.utils.robot_utils import precise_sleep
from lerobot.utils.visualization_utils import init_rerun, log_rerun_data

# ============ Parameter Section ============ #
parser = argparse.ArgumentParser()
parser.add_argument("--no_robot", action="store_true", help="Do not connect robot, only print actions")
parser.add_argument("--no_leader", action="store_true", help="Do not connect leader arm, only perform keyboard-controlled actions.")
parser.add_argument("--fps", type=int, default=50, help="Command/control frequency")
parser.add_argument(
    "--camera-fps",
    type=int,
    default=30,
    help="Camera request frequency; independent from command/control",
)
parser.add_argument(
    "--robot.remote_ip",
    "--remote_ip",
    dest="remote_ip",
    type=str,
    default="127.0.0.1",
    help="AlohaMini host IP address",
)
parser.add_argument(
    "--robot.id",
    "--robot_id",
    dest="robot_id",
    type=str,
    default="my_alohamini",
    help="Robot ID",
)
parser.add_argument(
    "--robot.robot_model",
    "--robot_model",
    dest="robot_model",
    type=str,
    default="alohamini1",
    choices=["alohamini1", "alohamini2", "alohamini2pro"],
    help="AlohaMini model. Must match the --robot_model used on the Pi host side.",
)
parser.add_argument(
    "--teleop.id",
    "--leader_id",
    dest="leader_id",
    type=str,
    default="so101_leader_bi",
    help="Leader arm device ID",
)
parser.add_argument(
    "--teleop.arm_profile",
    "--arm_profile",
    dest="arm_profile",
    type=str,
    default="so-arm-5dof",
    choices=["so-arm-5dof", "am-leader-6dof"],
    help="Leader arm profile selector.",
)

parser.add_argument(
    "--no_display",
    action="store_true",
    help="Do not start the Rerun viewer (automatic when no display is available).",
)

args = parser.parse_args()

NO_ROBOT = args.no_robot
NO_LEADER = args.no_leader
FPS = args.fps
DISPLAY = not args.no_display and bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
CAMERA_FPS = args.camera_fps
if FPS <= 0 or CAMERA_FPS <= 0:
    parser.error("--fps and --camera-fps must be positive")
if CAMERA_FPS > FPS:
    parser.error("--camera-fps must not exceed --fps")
# ========================================== #

if NO_ROBOT:
    print("🧪 NO_ROBOT mode enabled: robot will not connect, only print actions.")

if NO_LEADER:
    print("🧪 NO_LEADER mode enabled: leader arm will not connect, only print actions.")
# Create configs
robot_config = AlohaMiniClientConfig(
    remote_ip=args.remote_ip,
    id=args.robot_id,
    robot_model=args.robot_model,
)
bi_cfg = BiSOLeaderConfig(
    left_arm_config=SOLeaderConfig(
        port="/dev/am_arm_leader_left",
        arm_profile=args.arm_profile,
        # Match the AlohaMini follower's -100..100 range (it uses use_degrees=False).
        use_degrees=False,
    ),
    right_arm_config=SOLeaderConfig(
        port="/dev/am_arm_leader_right",
        arm_profile=args.arm_profile,
        # Match the AlohaMini follower's -100..100 range (it uses use_degrees=False).
        use_degrees=False,
    ),
    id=args.leader_id,
)
leader = BiSOLeader(bi_cfg)
keyboard_config = KeyboardTeleopConfig(id="my_laptop_keyboard")
keyboard = KeyboardTeleop(keyboard_config)
robot = AlohaMiniClient(robot_config)

# Connection logic
if not NO_ROBOT:
    robot.connect()
else:
    print("🧪 robot.connect() skipped, only printing actions.")

if not NO_LEADER:
    leader.connect()
else:
    print("🧪 robot.connect() skipped, only printing actions.")

keyboard.connect()



if DISPLAY:
    init_rerun(session_name="alohamini_teleop")
else:
    print("No display: Rerun viewer disabled.")
if not keyboard.is_connected:
    print("Keyboard unavailable: base and lift keyboard control disabled.")

if not robot.is_connected or not leader.is_connected or not keyboard.is_connected:
    print("⚠️ Warning: Some devices are not connected! Still running for debug.")

# The arm command path must never wait on camera traffic. Observations (state + JPEG
# frames) are fetched on their own thread; the control loop only reads the leader and
# sends commands. send_action() still refuses to command once the last valid feedback
# is older than the Host watchdog timeout, so a stalled observation thread stops motion.
latest_action: dict = {}
stop_event = threading.Event()


def observation_worker() -> None:
    next_camera_request_t = time.perf_counter()
    camera_interval_s = 1.0 / CAMERA_FPS
    while not stop_event.is_set():
        t0 = time.perf_counter()
        request_cameras = t0 >= next_camera_request_t
        if request_cameras:
            while next_camera_request_t <= t0:
                next_camera_request_t += camera_interval_s
        try:
            observation = robot.get_observation(include_cameras=request_cameras)
            if DISPLAY:
                log_rerun_data(observation, latest_action)
        except Exception:
            logging.exception("Observation update failed")
        precise_sleep(max(1.0 / FPS - (time.perf_counter() - t0), 0.0))


observation_thread = None
if not NO_ROBOT:
    observation_thread = threading.Thread(target=observation_worker, name="alohamini-observation", daemon=True)
    observation_thread.start()

try:
    while True:
        t0 = time.perf_counter()

        arm_actions = leader.get_action() if not NO_LEADER else {}
        arm_actions = {f"arm_{k}": v for k, v in arm_actions.items()}
        keyboard_keys = keyboard.get_action() if keyboard.is_connected else {}
        base_action = robot._from_keyboard_to_base_action(keyboard_keys)
        lift_action = robot._from_keyboard_to_lift_action(keyboard_keys)

        action = {**arm_actions, **base_action, **lift_action}
        latest_action = action

        if not NO_ROBOT:
            robot.send_action(action)
        elif DISPLAY:
            log_rerun_data({}, action)

        precise_sleep(max(1.0 / FPS - (time.perf_counter() - t0), 0.0))
finally:
    stop_event.set()
    if observation_thread is not None:
        observation_thread.join(timeout=1.0)
