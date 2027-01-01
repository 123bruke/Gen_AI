"""
Unit Tests for Computer Vision, YOLOv8 Object Detection, and Audio Processing
"""

import numpy as np
import pytest
import io
import wave
from unittest.mock import patch
from app.vision.yolo_detector import detector
from app.vision.image_encoder import encoder
from app.vision.audio_transcriber import (
    audio_service,
    AudioTranscriber,
    EmptyAudioError,
    TranscriptionProcessingError,
    TranscriptionModelUnavailableError,
)


def make_wav_bytes(sample_value=1000, frames=1600):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(sample_value.to_bytes(2, "little", signed=True) * frames)
    return buffer.getvalue()

def test_yolo_detection_on_synthetic_frame():
    # Create 300x300 RGB synthetic test frame
    frame = np.zeros((300, 300, 3), dtype=np.uint8)
    detections = detector.detect(frame)
    assert isinstance(detections, list)
    assert len(detections) > 0
    first = detections[0]
    assert "label" in first
    assert "box" in first
    assert len(first["box"]) == 4

def test_yolo_detection_summary():
    mock_detections = [
        {"label": "airplane", "confidence": 0.92, "box": [10, 10, 100, 100]},
        {"label": "person", "confidence": 0.85, "box": [20, 20, 50, 80]},
        {"label": "person", "confidence": 0.88, "box": [70, 20, 95, 80]}
    ]
    summary = detector.summarize_detections(mock_detections)
    assert "airplane" in summary
    assert "2 persons" in summary or "2 person" in summary

def test_multimodal_encoder_text_and_image():
    # Text encoding
    t_vec = encoder.encode_text("Ethiopian Airlines aviation hub")
    assert isinstance(t_vec, np.ndarray)
    assert t_vec.shape == (512,)
    # Vector should be normalized
    norm = np.linalg.norm(t_vec)
    assert pytest.approx(norm, rel=1e-3) == 1.0

    # Image encoding
    img_vec = encoder.encode_image("test_image_path.jpg")
    assert isinstance(img_vec, np.ndarray)
    assert img_vec.shape == (512,)
    assert pytest.approx(np.linalg.norm(img_vec), rel=1e-3) == 1.0

def test_audio_transcriber_and_tts():
    service = AudioTranscriber()
    service.providers = ["gemini"]
    with patch("app.llm.gemini_client.gemini_client.transcribe_audio", return_value="What is Newton's second law?"):
        res = service.transcribe(make_wav_bytes(), mime_type="audio/wav")
    assert res["text"] == "What is Newton's second law?"
    assert res["source"] == "gemini_multimodal"

    # Test speech synthesis
    tts_res = audio_service.synthesize_speech("Hello from VisionRAG")
    assert tts_res.get("status") == "synthesized"
    assert "format" in tts_res


def test_audio_transcriber_rejects_silent_audio():
    service = AudioTranscriber()
    service.providers = ["gemini"]
    with pytest.raises(EmptyAudioError):
        service.transcribe(make_wav_bytes(sample_value=0), mime_type="audio/wav")


def test_audio_transcriber_rejects_invalid_model_output():
    service = AudioTranscriber()
    service.providers = ["gemini"]
    with patch("app.llm.gemini_client.gemini_client.transcribe_audio", return_value="   "):
        with pytest.raises(TranscriptionProcessingError):
            service.transcribe(make_wav_bytes(), mime_type="audio/wav")


def test_audio_transcriber_reports_model_unavailable():
    service = AudioTranscriber()
    service.providers = ["gemini"]
    with patch("app.llm.gemini_client.gemini_client.transcribe_audio", return_value=None):
        with pytest.raises(TranscriptionModelUnavailableError):
            service.transcribe(make_wav_bytes(), mime_type="audio/wav")
