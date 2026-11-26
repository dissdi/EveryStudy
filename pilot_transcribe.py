"""Run local transcription with low-volume correction enabled by default."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

import numpy as np
from faster_whisper import WhisperModel
from faster_whisper.audio import decode_audio


SAMPLE_RATE = 16_000
FILTER_BLOCK = 30 * SAMPLE_RATE


def prepare_audio(audio):
    """Filter rumble and apply a smoothed, bounded gain to 16 kHz mono audio."""
    if not audio.size:
        return audio

    filtered = np.empty_like(audio, dtype=np.float32)
    for start in range(0, audio.size, FILTER_BLOCK):
        end = min(start + FILTER_BLOCK, audio.size)
        left = max(0, start - SAMPLE_RATE)
        right = min(audio.size, end + SAMPLE_RATE)
        chunk = audio[left:right]
        frequencies = np.fft.rfftfreq(chunk.size, 1 / SAMPLE_RATE)
        high_pass = frequencies**2 / (frequencies**2 + 150**2)
        low_pass = 4600**4 / (frequencies**4 + 4600**4)
        spectrum = np.fft.rfft(chunk) * high_pass * low_pass
        filtered[start:end] = np.fft.irfft(spectrum, n=chunk.size)[start-left:end-left]

    window = SAMPLE_RATE // 2
    starts = np.arange(0, audio.size, window)
    lengths = np.minimum(window, audio.size - starts)
    rms = np.empty(starts.size, dtype=np.float32)
    for i, (start, length) in enumerate(zip(starts, lengths)):
        rms[i] = np.sqrt(np.mean(filtered[start:start + length] ** 2))
    rms_floor = 0.0005
    target_rms = 0.045
    gain = np.clip(target_rms / np.maximum(rms, rms_floor), 0.75, 12.0)
    centers = starts + lengths / 2
    for start in range(0, audio.size, FILTER_BLOCK):
        end = min(start + FILTER_BLOCK, audio.size)
        smoothed_gain = np.interp(np.arange(start, end), centers, gain)
        filtered[start:end] = np.clip(filtered[start:end] * smoothed_gain, -0.95, 0.95)
    return filtered


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('audio', type=Path, help='Path to a recording')
    parser.add_argument('model', help='Local faster-whisper model directory or model name')
    parser.add_argument('--download-model', action='store_true',
                        help='Allow faster-whisper to download the selected model')
    parser.add_argument('result', type=Path, help='New JSON file for the draft transcript')
    parser.add_argument('--raw-audio', action='store_true', help='Skip correction for comparison')
    args = parser.parse_args()

    if args.result.suffix.lower() != '.json' or args.result.exists():
        parser.error('result must be a new .json file')

    audio = decode_audio(str(args.audio), sampling_rate=SAMPLE_RATE)
    if not args.raw_audio:
        audio = prepare_audio(audio)

    model_source = args.model if args.download_model else str(Path(args.model).resolve())
    model = WhisperModel(model_source, device='cpu', compute_type='int8',
                         cpu_threads=6, local_files_only=not args.download_model)
    segments, info = model.transcribe(
        audio, language='ko', beam_size=5, word_timestamps=True,
        condition_on_previous_text=False, no_speech_threshold=0.8,
    )
    result = {
        'source': str(args.audio.resolve()),
        'model': Path(args.model).name,
        'audio_correction': not args.raw_audio,
        'duration_s': info.duration,
        'segments': [asdict(segment) for segment in segments],
    }
    with args.result.open('x', encoding='utf-8') as output:
        json.dump(result, output, ensure_ascii=False, indent=2)


if __name__ == '__main__':
    main()
