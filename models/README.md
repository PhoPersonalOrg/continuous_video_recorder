# Face detector models

Offline presence-gap analysis prefers the OpenCV ResNet-10 SSD face detector.

Expected files in this directory:

- `deploy.prototxt`
- `res10_300x300_ssd_iter_140000.caffemodel`

Fetch them with:

```bash
uv run python scripts/fetch_face_models.py
```

If these files are missing, the analyzer falls back to OpenCV's built-in Haar cascade.
