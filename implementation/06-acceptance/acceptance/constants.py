from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
IMPLEMENTATION_ROOT = ROOT.parent

PYTHON_RUNTIME = Path(
    r"C:\Users\27945\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
)
NODE_RUNTIME = Path(
    r"C:\Users\27945\.cache\codex-runtimes\codex-primary-runtime\dependencies\node\bin\node.exe"
)

CATEGORIES = ("plus", "pro_5x", "pro_20x")
SUPER_STORE_SHA256 = "7EC487E960422F7D9E480FCF703D05C81DEB078D6FBA3FADFC20998227B0A5E8"
RECHARGE_APP_BASELINE_SHA256 = (
    "F0EB53613A8A03230E959B026FF47D088154C2E9E11783AD97A998D6972CAA08"
)
RECHARGE_CONTROL_BASELINE_SHA256 = (
    "1C46F78D9B9C3B001AEFCD7B765E5B23FDD696B6012C0A1E0D6E0BFB6AC039F9"
)

ALLOWED_RELEASE_OBJECTS = (
    "recharge-app",
    "recharge-control",
)

GROUP_DIRECTORIES = {
    "01": "01-cdk-domain",
    "02": "02-store-contract",
    "03": "03-order-queue",
    "04": "04-card-pools",
}
