import json,sys,wave,hashlib
from pathlib import Path
from vieneu import Vieneu

def narrate(day):
    plan = json.loads((day / "episode.json").read_text(encoding="utf8"))
    out = day / "composition"
    out.mkdir(exist_ok=True)
    tts = None
    track = []
    nano = plan.get("voice_model") == "v3nano"
    for line in plan["lines"]:
        name = hashlib.sha256((("nano:" if nano else "") + plan["voice"] + "\0" + line).encode()).hexdigest()[:20]
        path = out / (name + ".wav")
        if not path.exists():
            if tts is None:
                tts = Vieneu(mode="v3nano") if nano else Vieneu(backend="onnx")
            tmp = path.with_suffix(".tmp.wav")
            tts.save(tts.infer(line, voice=plan["voice"]), str(tmp))
            tmp.replace(path)
        with wave.open(str(path)) as f:
            duration = f.getnframes() / f.getframerate()
            if duration < .3 or duration > 18:
                raise ValueError(f"Check narration for {line}")
        track.append(dict(file=path.name, text=line, duration=duration))
    (out / "track.json").write_text(json.dumps(track, ensure_ascii=False), encoding="utf8")

if __name__ == "__main__":
    narrate(Path(sys.argv[1]))
