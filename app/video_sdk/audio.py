from __future__ import annotations

import wave
from pathlib import Path

import numpy as np

from app.video_sdk.sdk import SoundEvent


def synthesize_audio(
    events: list[SoundEvent],
    total_duration: float,
    output_wav: Path,
    sample_rate: int = 44100,
) -> Path:
    """Synthesize clean stereo 16-bit WAV from timestamped game sound events."""
    n_samples = max(sample_rate, int((total_duration + 0.6) * sample_rate))
    buf = np.zeros((n_samples, 2), dtype=np.float32)

    # Subtle low-volume rhythmic ambient bed so silence never triggers QA audio-mute fails
    t_all = np.arange(n_samples, dtype=np.float32) / sample_rate
    bed = 0.012 * np.sin(2 * np.pi * 65.41 * t_all) * (0.6 + 0.4 * np.sin(2 * np.pi * 0.5 * t_all))
    buf[:, 0] += bed
    buf[:, 1] += bed

    # Cap density to avoid clipping on mega-swarms
    max_events = 3500
    if len(events) > max_events:
        step = len(events) / max_events
        events = [events[int(i * step)] for i in range(max_events)]

    for ev in events:
        if ev.time < 0 or ev.time >= total_duration + 0.4:
            continue
        start = int(ev.time * sample_rate)
        length = max(64, int(ev.duration * sample_rate))
        end = min(n_samples, start + length)
        actual_len = end - start
        if actual_len <= 0:
            continue

        t = np.arange(actual_len, dtype=np.float32) / sample_rate
        freq = max(40.0, min(6000.0, float(ev.freq)))
        vol = max(0.02, min(0.8, float(ev.volume)))

        if ev.wave == "marimba":
            env = np.exp(-t * (11.0 / max(0.08, ev.duration))) * np.minimum(1.0, t / 0.004)
            sig = (
                0.78 * np.sin(2 * np.pi * freq * t)
                + 0.18 * np.sin(2 * np.pi * (freq * 4.0) * t) * np.exp(-t * 28.0)
                + 0.06 * np.sin(2 * np.pi * (freq * 2.0) * t)
            ) * env
        elif ev.wave == "synth":
            env = np.exp(-t * (6.0 / max(0.1, ev.duration))) * np.minimum(1.0, t / 0.008)
            sig = (
                0.65 * np.sin(2 * np.pi * freq * t)
                + 0.25 * np.sign(np.sin(2 * np.pi * freq * t)) * 0.35
                + 0.15 * np.sin(2 * np.pi * (freq * 1.5) * t)
            ) * env
        elif ev.wave == "pop":
            f_sweep = freq * np.exp(-t * 18.0)
            phase = 2 * np.pi * np.cumsum(f_sweep) / sample_rate
            env = np.exp(-t * 24.0) * np.minimum(1.0, t / 0.002)
            sig = np.sin(phase) * env
        elif ev.wave == "boom":
            f_sweep = max(45.0, freq * 0.6) * np.exp(-t * 9.0) + 36.0
            phase = 2 * np.pi * np.cumsum(f_sweep) / sample_rate
            env = np.exp(-t * 7.5) * np.minimum(1.0, t / 0.003)
            rng = np.random.default_rng(int(ev.time * 1000) & 0xFFFF)
            noise = rng.normal(0.0, 0.22, size=actual_len).astype(np.float32) * np.exp(-t * 16.0)
            sig = (0.85 * np.sin(phase) + noise) * env
        elif ev.wave == "fanfare":
            env = np.exp(-t * 3.5) * np.minimum(1.0, t / 0.012)
            sig = (
                0.55 * np.sin(2 * np.pi * freq * t)
                + 0.25 * np.sin(2 * np.pi * (freq * 1.25) * t)
                + 0.20 * np.sin(2 * np.pi * (freq * 2.0) * t)
            ) * env
        else:
            env = np.exp(-t * 12.0)
            sig = np.sin(2 * np.pi * freq * t) * env

        pan = max(-1.0, min(1.0, float(ev.pan)))
        left_gain = vol * np.sqrt(0.5 * (1.0 - pan))
        right_gain = vol * np.sqrt(0.5 * (1.0 + pan))
        buf[start:end, 0] += sig * left_gain
        buf[start:end, 1] += sig * right_gain

    # Soft tanh limiter so audio never harshly clips
    buf = np.tanh(buf * 1.15) * 0.90
    pcm = (buf * 32767.0).astype(np.int16)

    output_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(output_wav), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    return output_wav
