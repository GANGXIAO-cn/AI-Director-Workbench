import subprocess
import sys
from pathlib import Path

SKILL_FINECUT = Path(__file__).resolve().parents[2] / "resources/skills/milo-leo-finecut/finecut"


def test_burn_brand_and_ticket_captions(tmp_path):
    sys.path.insert(0, str(SKILL_FINECUT))
    try:
        import workbench_run
        from common import set_frame

        set_frame(360, 640)
        raw = tmp_path / "cut_raw.mov"
        subprocess.run([
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=0x223344:s=360x640:r=30:d=1.0",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(raw),
        ], check=True)

        class DummyTL:
            total = 1.0

        caps = [{"t0": 0.1, "t1": 0.9, "text": "A little *MILO*. Every day.", "kicker": "PLAN A"}]

        # 1. Default brand large-font motion captions
        out_brand = workbench_run._burn_optional_captions(tmp_path, {}, {"captionStyle": "brand", "captions": caps}, DummyTL)
        assert out_brand == "cut_sub.mov"
        assert (tmp_path / "cut_sub.mov").stat().st_size > 1000

        # 2. Ticket card captions
        (tmp_path / "cut_sub.mov").unlink()
        out_ticket = workbench_run._burn_optional_captions(tmp_path, {}, {"captionStyle": "ticket", "captions": caps}, DummyTL)
        assert out_ticket == "cut_sub.mov"
        assert (tmp_path / "cut_sub.mov").stat().st_size > 1000

        # 3. Off disables captions
        assert workbench_run._burn_optional_captions(tmp_path, {}, {"captionStyle": "off", "captions": caps}, DummyTL) == "cut_raw.mov"
    finally:
        if str(SKILL_FINECUT) in sys.path:
            sys.path.remove(str(SKILL_FINECUT))
