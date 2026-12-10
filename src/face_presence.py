"""Face-only presence detection (DNN ResNet-10 SSD with cached Haar fallback)."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

logger = logging.getLogger(__name__)

_DEFAULT_MODELS_DIR = Path(__file__).resolve().parent.parent / "models"
_PROTOTXT_NAME = "deploy.prototxt"
_CAFFEMODEL_NAME = "res10_300x300_ssd_iter_140000.caffemodel"


def default_models_dir() -> Path:
    return _DEFAULT_MODELS_DIR


def dnn_model_paths(models_dir: Optional[Path] = None) -> tuple[Path, Path]:
    root = Path(models_dir) if models_dir is not None else default_models_dir()
    return root / _PROTOTXT_NAME, root / _CAFFEMODEL_NAME


class FacePresenceDetector:
    """Detect whether any face is present in a BGR frame.

    Prefers OpenCV DNN ResNet-10 SSD when model files exist under ``models/``;
    otherwise falls back to a cached Haar cascade.
    """

    def __init__(
        self,
        *,
        face_confidence: float = 0.5,
        models_dir: Optional[Path] = None,
        min_face_size: tuple[int, int] = (30, 30),
    ) -> None:
        self.face_confidence = float(face_confidence)
        self.min_face_size = min_face_size
        self.models_dir = Path(models_dir) if models_dir is not None else default_models_dir()
        self.backend: str = "haar"
        self._face_net: Optional[cv2.dnn.Net] = None
        self._haar: Optional[cv2.CascadeClassifier] = None
        self._load_detector()

    def _load_detector(self) -> None:
        prototxt, caffemodel = dnn_model_paths(self.models_dir)
        if prototxt.exists() and caffemodel.exists():
            try:
                self._face_net = cv2.dnn.readNetFromCaffe(str(prototxt), str(caffemodel))
                self.backend = "dnn"
                logger.info("Loaded DNN face detector from %s", self.models_dir)
                return
            except Exception as exc:
                logger.warning("Failed to load DNN face detector: %s. Falling back to Haar.", exc)
                self._face_net = None

        cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        self._haar = cv2.CascadeClassifier(cascade_path)
        if self._haar.empty():
            raise RuntimeError(f"Failed to load Haar cascade from {cascade_path}")
        self.backend = "haar"
        logger.info(
            "DNN models not found under %s; using Haar cascade face detector",
            self.models_dir,
        )

    def detect_face(self, frame: np.ndarray) -> bool:
        """Return True if at least one face is detected in ``frame`` (BGR)."""
        if frame is None or frame.size == 0:
            return False
        if self._face_net is not None:
            return self._detect_dnn(frame)
        return self._detect_haar(frame)

    def _detect_dnn(self, frame: np.ndarray) -> bool:
        assert self._face_net is not None
        try:
            blob = cv2.dnn.blobFromImage(
                cv2.resize(frame, (300, 300)),
                1.0,
                (300, 300),
                (104.0, 177.0, 123.0),
            )
            self._face_net.setInput(blob)
            detections = self._face_net.forward()
            for i in range(detections.shape[2]):
                confidence = float(detections[0, 0, i, 2])
                if confidence > self.face_confidence:
                    return True
            return False
        except Exception as exc:
            logger.warning("Error in DNN face detection: %s", exc)
            return False

    def _detect_haar(self, frame: np.ndarray) -> bool:
        if self._haar is None:
            return False
        try:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            faces = self._haar.detectMultiScale(
                gray,
                scaleFactor=1.1,
                minNeighbors=5,
                minSize=self.min_face_size,
            )
            return len(faces) > 0
        except Exception as exc:
            logger.warning("Error in Haar face detection: %s", exc)
            return False
