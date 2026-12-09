"""Run run_detector.py across multiple cameras defined in a JSON config file.

Usage:
    python run_multi.py --config cameras.example.json
"""
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path


def build_command(cam: dict, python_exe: str, script: Path, api_url: str | None) -> list[str]:
    cmd = [python_exe, str(script), "--source", str(cam["source"]), "--camera-id", str(cam["camera_id"])]
    if cam.get("stride") is not None:
        cmd += ["--stride", str(cam["stride"])]
    if cam.get("threshold") is not None:
        cmd += ["--threshold", str(cam["threshold"])]
    if cam.get("cooldown") is not None:
        cmd += ["--cooldown", str(cam["cooldown"])]
    if api_url:
        cmd += ["--api-url", api_url]
    return cmd


def main():
    p = argparse.ArgumentParser(description="Multi-camera launcher for ResQVision AI detector")
    p.add_argument("--config", required=True, help="JSON array of {camera_id, source, ...}")
    p.add_argument("--api-url", default=None, help="Override RESQVISION_API_URL for all workers")
    args = p.parse_args()

    cameras = json.loads(Path(args.config).read_text(encoding="utf-8"))
    if not cameras:
        sys.exit("No cameras configured.")
    script = Path(__file__).resolve().parent / "run_detector.py"
    procs = []
    try:
        for cam in cameras:
            cmd = build_command(cam, sys.executable, script, args.api_url)
            print(f"[multi] starting {cam['camera_id']} -> {cam['source']}")
            procs.append(subprocess.Popen(cmd))
        while any(proc.poll() is None for proc in procs):
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[multi] stopping all detectors...")
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.terminate()
        for proc in procs:
            proc.wait(timeout=10)


if __name__ == "__main__":
    main()
