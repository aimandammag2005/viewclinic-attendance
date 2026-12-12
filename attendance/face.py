"""محرك التعرف على الوجه الفعلي (OpenCV YuNet + SFace).

- لا تُخزَّن أي صورة خام إطلاقاً: تُحلَّل الإطارات في الذاكرة ثم تُحوَّل إلى
  بصمة رياضية (embedding) من 128 قيمة تُخزَّن مشفّرة/مجزَّأة في قاعدة البيانات.
- يعمل الملف بدون أي اتصال بالإنترنت بعد توفّر ملفي النموذج داخل مجلد models.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import shutil
import tempfile
import threading
from pathlib import Path

import numpy as np

MODELS_DIR = Path(__file__).with_name("models")
DETECTOR_MODEL = MODELS_DIR / "face_detection_yunet_2023mar.onnx"
RECOGNIZER_MODEL = MODELS_DIR / "face_recognition_sface_2021dec.onnx"

# عتبة التشابه لجيب التمام المعتمدة في SFace (OpenCV Zoo).
COSINE_THRESHOLD = 0.363
# أقل مساحة مقبولة للوجه داخل الإطار (بالبكسل) لضمان جودة كافية.
MIN_FACE_PX = 60
DETECTION_SCORE = 0.70
# أقل تطابق بين إطاري التحقق لنفس الشخص.
FRAME_CONSISTENCY = 0.45
# أقل حركة بكسل بين الإطارات لاعتبارها فحص حيوية (وليس صورة ثابتة).
LIVENESS_MIN_MOTION = 1.4
LIVENESS_MAX_MOTION = 45.0

_lock = threading.Lock()
_detector = None
_recognizer = None
_load_error: str | None = None


class FaceError(Exception):
    """خطأ قابل للعرض للمستخدم في مسار التحقق بالوجه."""


MODEL_URLS = {
    DETECTOR_MODEL.name: (
        "https://github.com/opencv/opencv_zoo/raw/main/models/"
        "face_detection_yunet/face_detection_yunet_2023mar.onnx"
    ),
    RECOGNIZER_MODEL.name: (
        "https://github.com/opencv/opencv_zoo/raw/main/models/"
        "face_recognition_sface/face_recognition_sface_2021dec.onnx"
    ),
}
MIN_MODEL_BYTES = {DETECTOR_MODEL.name: 150_000, RECOGNIZER_MODEL.name: 30_000_000}


def models_present() -> bool:
    return (
        DETECTOR_MODEL.exists()
        and RECOGNIZER_MODEL.exists()
        and DETECTOR_MODEL.stat().st_size >= MIN_MODEL_BYTES[DETECTOR_MODEL.name]
        and RECOGNIZER_MODEL.stat().st_size >= MIN_MODEL_BYTES[RECOGNIZER_MODEL.name]
    )


def download_models(force: bool = False) -> list[str]:
    """تنزيل ملفي النموذج إن لم يكونا موجودين أو كانا ناقصين."""
    import urllib.request

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    messages: list[str] = []
    for name, url in MODEL_URLS.items():
        target = MODELS_DIR / name
        minimum = MIN_MODEL_BYTES[name]
        if not force and target.exists() and target.stat().st_size >= minimum:
            messages.append(f"موجود مسبقاً: {name}")
            continue
        temp = target.with_suffix(target.suffix + ".part")
        try:
            with urllib.request.urlopen(url, timeout=180) as source, open(temp, "wb") as target_file:
                shutil.copyfileobj(source, target_file)
            if temp.stat().st_size < minimum:
                raise FaceError(f"الملف الذي تم تنزيله ناقص: {name}")
            temp.replace(target)
            messages.append(f"تم تنزيل: {name}")
        except FaceError:
            raise
        except Exception as exc:
            raise FaceError(f"تعذر تنزيل {name}: {exc}") from exc
        finally:
            if temp.exists():
                temp.unlink(missing_ok=True)
    return messages


def engine_status() -> dict:
    if not models_present():
        return {
            "available": False,
            "reason": "ملفات نموذج التعرف على الوجه غير موجودة في مجلد attendance/models.",
        }
    try:
        _load()
    except FaceError as exc:
        return {"available": False, "reason": str(exc)}
    return {"available": True, "reason": "", "threshold": COSINE_THRESHOLD}


def _cv_path(path: Path) -> str:
    """OpenCV لا يقرأ مسارات تحتوي حروفاً عربية على Windows، فننسخ النموذج لمسار ASCII."""
    text = str(path)
    if text.isascii():
        return text
    cache = Path(tempfile.gettempdir()) / "attendance_face_models"
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / path.name
    if not target.exists() or target.stat().st_size != path.stat().st_size:
        shutil.copyfile(path, target)
    return str(target)


def _load():
    """تحميل النموذج مرة واحدة فقط (مع قفل لسلامة التزامن)."""
    global _detector, _recognizer, _load_error
    if _detector is not None and _recognizer is not None:
        return _detector, _recognizer
    if not models_present():
        raise FaceError(
            "محرك التعرف على الوجه غير متوفر: ملفات النموذج مفقودة. "
            "شغّل الأمر python -m flask --app app download-models أو راجع دليل التشغيل."
        )
    with _lock:
        if _detector is not None and _recognizer is not None:
            return _detector, _recognizer
        try:
            import cv2  # استيراد مؤجل حتى لا يتعطل التطبيق إن لم تتوفر المكتبة

            _detector = cv2.FaceDetectorYN.create(
                _cv_path(DETECTOR_MODEL), "", (320, 320), DETECTION_SCORE, 0.3, 5000
            )
            _recognizer = cv2.FaceRecognizerSF.create(_cv_path(RECOGNIZER_MODEL), "")
            _load_error = None
        except FaceError:
            raise
        except Exception as exc:  # pragma: no cover - يعتمد على بيئة التشغيل
            _detector = _recognizer = None
            _load_error = f"تعذر تحميل محرك التعرف على الوجه: {exc}"
            raise FaceError(
                "تعذر تحميل محرك التعرف على الوجه. تأكد من تثبيت opencv-contrib-python "
                "ومن سلامة ملفات النموذج."
            ) from exc
    return _detector, _recognizer


def _decode_image(data_url: str):
    import cv2

    if not data_url or not isinstance(data_url, str):
        raise FaceError("لم يصل إطار من الكاميرا. أعد المحاولة.")
    payload = data_url.strip()
    if payload.startswith("data:"):
        try:
            payload = payload.split(",", 1)[1]
        except IndexError as exc:
            raise FaceError("صيغة صورة الكاميرا غير صالحة.") from exc
    try:
        raw = base64.b64decode(payload, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise FaceError("تعذر قراءة صورة الكاميرا. أعد المحاولة.") from exc
    if len(raw) > 4 * 1024 * 1024:
        raise FaceError("حجم صورة الكاميرا كبير جداً.")
    buffer = np.frombuffer(raw, dtype=np.uint8)
    image = cv2.imdecode(buffer, cv2.IMREAD_COLOR)
    if image is None:
        raise FaceError("صورة الكاميرا غير صالحة. أعد المحاولة.")
    return image


def _frames_payload(frames) -> list[str]:
    if isinstance(frames, str):
        try:
            frames = json.loads(frames)
        except (ValueError, TypeError):
            frames = [frames] if frames.strip() else []
    if not isinstance(frames, (list, tuple)):
        frames = []
    return [f for f in frames if isinstance(f, str) and f.strip()][:5]


def _extract(image):
    """يعيد (feature, detection_score, bbox) لأكبر وجه في الصورة."""
    detector, recognizer = _load()
    height, width = image.shape[:2]
    with _lock:
        detector.setInputSize((width, height))
        _, faces = detector.detect(image)
        if faces is None or len(faces) == 0:
            raise FaceError("لم يتم اكتشاف وجه واضح. اقترب من الكاميرا وحسّن الإضاءة.")
        face = max(faces, key=lambda row: float(row[2]) * float(row[3]))
        x, y, w, h = (float(v) for v in face[:4])
        if w < MIN_FACE_PX or h < MIN_FACE_PX:
            raise FaceError("الوجه صغير جداً في الإطار. اقترب من الكاميرا أكثر.")
        if float(face[-1]) < DETECTION_SCORE:
            raise FaceError("جودة اكتشاف الوجه منخفضة. حسّن الإضاءة وأعد المحاولة.")
        if len(faces) > 1:
            # نختار الأقرب/الأكبر لكن نرفض وجود أكثر من وجه واضح لتجنب الالتباس.
            second = sorted(faces, key=lambda row: float(row[2]) * float(row[3]), reverse=True)[1]
            if float(second[-1]) >= DETECTION_SCORE:
                raise FaceError("يوجد أكثر من وجه في الإطار. تأكد من وجود شخص واحد فقط.")
        aligned = recognizer.alignCrop(image, face)
        feature = recognizer.feature(aligned).flatten().astype(np.float32)
    return feature, float(face[-1]), (x, y, w, h)


def _normalize(vector) -> np.ndarray:
    arr = np.asarray(vector, dtype=np.float32).flatten()
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-8:
        raise FaceError("بصمة الوجه غير صالحة. أعد تسجيل القالب.")
    return arr / norm


def cosine(left, right) -> float:
    """تشابه جيب التمام بين بصمتين (0..1 عملياً)."""
    return float(np.dot(_normalize(left), _normalize(right)))


def _motion(images) -> float:
    """متوسط فرق البكسل بين إطارات متتالية (مؤشر حيوية/حركة بسيط)."""
    import cv2

    if len(images) < 2:
        return 0.0
    grays = []
    for image in images:
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        grays.append(cv2.resize(gray, (64, 64)).astype(np.float32))
    diffs = [float(np.mean(np.abs(grays[i] - grays[i - 1]))) for i in range(1, len(grays))]
    return float(np.mean(diffs))


def enroll_frames(frames) -> dict:
    """يبني قالب وجه من 1-5 إطارات ويتحقق من اتساقها."""
    payload = _frames_payload(frames)
    if not payload:
        raise FaceError("التقط صورة وجهك أولاً ثم أعد المحاولة.")
    features = []
    scores = []
    images = []
    for data_url in payload:
        image = _decode_image(data_url)
        try:
            feature, score, _ = _extract(image)
        except FaceError:
            continue
        features.append(feature)
        scores.append(score)
        images.append(image)
    if not features:
        raise FaceError("لم نتمكن من التقاط وجه واضح. تأكد من الإضاءة والنظر للكاميرا.")
    if len(features) > 1:
        comparisons = [
            cosine(features[i], features[i - 1]) for i in range(1, len(features))
        ]
        if min(comparisons) < FRAME_CONSISTENCY:
            raise FaceError(
                "الصور الملتقطة غير متسقة. أعد التسجيل مع تثبيت الوجه وتجنب تغيير الشخص."
            )
    embedding = _normalize(np.mean([_normalize(f) for f in features], axis=0))
    digest = hashlib.sha256(embedding.tobytes()).hexdigest()
    return {
        "embedding": embedding.tolist(),
        "template_hash": digest,
        "samples": len(features),
        "quality": round(float(np.mean(scores)), 3),
        "motion": round(_motion(images), 2),
    }


def verify_frames(frames, stored_embedding, require_liveness: bool = True) -> tuple[bool, str, float | None]:
    """يتحقق من تطابق الوجه مع القالب المخزّن، مع فحص حركة عند تفعيل الحيوية."""
    payload = _frames_payload(frames)
    if not payload:
        raise FaceError("لم يصل إطار من الكاميرا. شغّل الكاميرا وأعد المحاولة.")
    try:
        stored = json.loads(stored_embedding) if isinstance(stored_embedding, str) else stored_embedding
    except (ValueError, TypeError) as exc:
        raise FaceError("قالب الوجه المخزّن غير صالح. أعد تسجيل القالب.") from exc
    if not stored:
        raise FaceError("لا توجد بصمة وجه مخزّنة. سجّل قالب الوجه أولاً.")

    features = []
    images = []
    errors = []
    for data_url in payload:
        image = _decode_image(data_url)
        images.append(image)
        try:
            feature, _, _ = _extract(image)
        except FaceError as exc:
            errors.append(str(exc))
            continue
        features.append(feature)
    if not features:
        raise FaceError(errors[0] if errors else "لم يتم اكتشاف وجه واضح.")
    if require_liveness:
        if len(features) < 2:
            raise FaceError("فحص الحيوية يحتاج إطارين على الأقل. أعد المحاولة مع تحريك الرأس قليلاً.")
        if _motion(images) < LIVENESS_MIN_MOTION:
            raise FaceError("لم يُرصد أي حركة أمام الكاميرا. حرّك رأسك قليلاً ثم أعد المحاولة.")
    if len(features) > 1:
        comparisons = [cosine(features[i], features[i - 1]) for i in range(1, len(features))]
        if min(comparisons) < FRAME_CONSISTENCY:
            raise FaceError("تغيّر الوجه بين الإطارات. تأكد من بقاء نفس الشخص أمام الكاميرا.")

    scores = [cosine(feature, stored) for feature in features]
    best = max(scores)
    if best < COSINE_THRESHOLD:
        return False, "الوجه لا يطابق القالب المسجل لهذا الموظف.", round(best, 4)
    return True, "تم التحقق من الوجه بنجاح.", round(best, 4)
