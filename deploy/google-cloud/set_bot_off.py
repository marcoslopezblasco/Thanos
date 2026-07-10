import os
import sys


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
BACKEND = os.path.join(ROOT, "backend")
sys.path.insert(0, BACKEND)

from dotenv import load_dotenv  # noqa: E402


load_dotenv(os.path.join(ROOT, ".env"))

from store import store  # noqa: E402


store.set_bot_mode("off")
store.set_state("bot_warmup_complete", False)
store.set_state("bot_consecutive_failures", 0)
store.log(
    "warning",
    "cloud_safe_boot",
    "Bot mode forced OFF during Google Cloud provisioning; turn it back on after cutover checks.",
    {},
)
print("Bot mode set to OFF for safe cloud boot.")
