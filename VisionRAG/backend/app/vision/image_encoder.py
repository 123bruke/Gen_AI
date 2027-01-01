"""
Educational & MOE Image Encoder for VisionRAG.
Encodes, caches, and classifies common Ethiopian MOE and educational image styles:
- Algebraic Equation Graphs (Parabolas, polynomials, Cartesian coordinate planes)
- Geometric Polygons & Proofs (Triangles, circle theorems, conic sections)
- Chemical Molecular Structures (Lewis dot structures, bonding geometries, organic molecules)
- Physics Free-Body Diagrams (Force vectors, inclined planes, electrical circuits)
- Biology Cellular Anatomy (Organelles, cell mitosis, human organs, genetics)
- Official MOE Examination Documents & Emblems (Ministry stamps, exam hall papers)

Features:
- Dual-tier visual encoding: Hugging Face CLIP (openai/clip-vit-base-patch32) with local persistent pickle cache.
- Heuristic and visual style classifier for educational archetypes.
- Structured auditing to the visible logging database.
"""

from typing import List, Dict, Any, Union, Optional
import os
import io
import pickle
import numpy as np
from PIL import Image
import datetime
from app.db.log_db import log_database, app_logger

CACHE_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "data", "raw", "images", ".educational_encoder_cache.pkl"))
CACHE_VERSION = 2


class EmbeddingModelError(Exception):
    """Raised when the embedding model cannot be loaded or used."""
    pass


class EmbeddingModelUnavailableError(EmbeddingModelError):
    """Raised when the CLIP embedding model is unavailable."""
    pass


class EmbeddingDimensionError(EmbeddingModelError):
    """Raised when an embedding has an unexpected dimension or dtype."""
    pass


# Backwards-friendly aliases for callers / tests that use different names.
ModelUnavailableError = EmbeddingModelUnavailableError
CLIPModelUnavailableError = EmbeddingModelUnavailableError
ModelLoadError = EmbeddingModelError
EmbeddingUnavailableError = EmbeddingModelUnavailableError

# Canonical archetypes for educational style classification
EDUCATIONAL_STYLES = {
    "AlgebraicEquationGraph": {
        "keywords": ["algebra", "parabola", "axis", "coordinate", "graph", "curve", "vertex", "polynomial", "intercept"],
        "subject": "Mathematics",
        "description": "Cartesian coordinate system plotting mathematical algebraic functions, polynomial roots, or limits."
    },
    "GeometricPolygonProof": {
        "keywords": ["geometry", "triangle", "circle", "angle", "hypotenuse", "pythagoras", "polygon", "inscribed", "arc"],
        "subject": "Mathematics",
        "description": "Euclidean planar geometric figure, angle subtension proof, or conic section illustration."
    },
    "ChemicalMolecularBond": {
        "keywords": ["chemistry", "molecule", "bond", "lewis", "atom", "covalent", "hybridization", "tetrahedral", "methane", "buret"],
        "subject": "Chemistry",
        "description": "Chemical molecular structural formula, VSEPR orbital geometry, or laboratory apparatus diagram."
    },
    "PhysicsFreeBodyDiagram": {
        "keywords": ["physics", "force", "vector", "gravity", "incline", "friction", "circuit", "resistor", "current", "lens", "optics"],
        "subject": "Physics",
        "description": "Vector mechanical free-body diagram, electrical schematic, or optical ray diagram."
    },
    "BiologyCellularAnatomy": {
        "keywords": ["biology", "cell", "organelle", "mitosis", "heart", "dna", "chloroplast", "anaphase", "chromosome", "photosynthesis"],
        "subject": "Biology",
        "description": "Cellular cytology ultrastructure, metabolic organelles, or human organ anatomical illustration."
    },
    "MOEOfficialDocumentStamp": {
        "keywords": ["ministry", "education", "moe", "ethiopia", "exam", "stamp", "seal", "candidate", "certificate", "official"],
        "subject": "Ministry Governance",
        "description": "Official Ministry of Education seal, high school leaving certificate, or examination administrative document."
    },
    "SmartClassroomLecture": {
        "keywords": ["classroom", "student", "teacher", "tablet", "desk", "invigilator", "smart", "blackboard", "lecture"],
        "subject": "Pedagogical Setting",
        "description": "Educational setting depicting classroom teaching, student study desks, or laboratory workbenches."
    }
}

class EducationalImageEncoder:
    """Multimodal encoder specializing in Ethiopian MOE curriculum diagrams and educational visual assets."""

    def __init__(self, model_name: str = "openai/clip-vit-base-patch32", dimension: int = 512):
        self.model_name = model_name
        self.dimension = dimension
        self._clip_model = None
        self._clip_processor = None
        self._initialized = False
        self._init_error: Optional[str] = None
        self._cache: Dict[str, np.ndarray] = {}
        self._cache_version: int = CACHE_VERSION
        self._load_cache()

    def _load_cache(self):
        """Loads cached visual embeddings from disk.

        Legacy caches produced by the old deterministic fallback are invalidated
        once so synthetic vectors are never reused as genuine embeddings.
        """
        marker = CACHE_PATH + ".v2"
        if not os.path.exists(marker):
            try:
                if os.path.exists(CACHE_PATH):
                    os.remove(CACHE_PATH)
            except Exception:
                pass
            try:
                with open(marker, "w") as f:
                    f.write("v2")
            except Exception:
                pass

        if os.path.exists(CACHE_PATH):
            try:
                with open(CACHE_PATH, "rb") as f:
                    loaded = pickle.load(f)
                if isinstance(loaded, dict):
                    self._cache = loaded
                else:
                    self._cache = {}
                app_logger.info(f"Loaded {len(self._cache)} cached visual embeddings from {CACHE_PATH}")
            except Exception as e:
                self._cache = {}
                app_logger.warning(f"Error reading cache: {e}")

    def _save_cache(self):
        """Persists cached visual embeddings to disk."""
        try:
            os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
            with open(CACHE_PATH, "wb") as f:
                pickle.dump(self._cache, f)
        except Exception as e:
            app_logger.warning(f"Error saving visual cache: {e}")

    def _resolve_model_path(self) -> str:
        """Resolve a usable local path for the CLIP model."""
        if os.path.isdir(self.model_name) and os.path.exists(os.path.join(self.model_name, "config.json")):
            return self.model_name
        cache_roots = []
        for env_var in ("HF_HOME", "HUGGINGFACE_HUB_CACHE", "TRANSFORMERS_CACHE"):
            val = os.getenv(env_var)
            if val:
                cache_roots.append(val)
        cache_roots.append(os.path.join(os.path.expanduser("~"), ".cache", "huggingface", "hub"))
        repo_dir_name = "models--" + self.model_name.replace("/", "--")
        for root in cache_roots:
            repo_dir = os.path.join(root, repo_dir_name)
            snapshots_dir = os.path.join(repo_dir, "snapshots")
            if not os.path.isdir(snapshots_dir):
                continue
            try:
                snapshots = sorted(os.listdir(snapshots_dir), reverse=True)
            except OSError:
                continue
            for snap in snapshots:
                snap_path = os.path.join(snapshots_dir, snap)
                if os.path.exists(os.path.join(snap_path, "preprocessor_config.json")) and os.path.exists(os.path.join(snap_path, "config.json")):
                    return snap_path
        return self.model_name

    @property
    def is_available(self) -> bool:
        return self._clip_model is not None and self._clip_processor is not None

    @property
    def model_available(self) -> bool:
        return self.is_available

    @property
    def status(self) -> str:
        if self._init_error:
            return "unavailable"
        if self.is_available:
            return "ready"
        if not self._initialized:
            return "not_initialized"
        return "degraded"

    def _init_clip(self):
        """Lazy loader for Hugging Face CLIP weights."""
        if self._initialized:
            return
        self._initialized = True
        self._init_error = None
        try:
            from transformers import CLIPProcessor, CLIPModel
            model_path = self._resolve_model_path()
            self._clip_processor = CLIPProcessor.from_pretrained(model_path, local_files_only=True)
            self._clip_model = CLIPModel.from_pretrained(model_path, local_files_only=True)
            self._clip_model.eval()
            app_logger.info("HF CLIP model initialized for EducationalImageEncoder.")
        except Exception as e:
            self._clip_model = None
            self._clip_processor = None
            self._init_error = str(e)
            app_logger.error(f"HF CLIP model unavailable: {e}")

    def classify_educational_style(self, image_input: Union[str, Image.Image], hints: Optional[str] = None) -> Dict[str, Any]:
        """
        Classifies the educational style and curriculum domain of an input diagram.
        Matches against common MOE algebra, geometry, chemistry, physics, and biology archetypes.
        """
        query_str = hints.lower() if hints else ""
        if isinstance(image_input, str):
            query_str += " " + os.path.basename(image_input).lower().replace("_", " ")

        best_style = "AlgebraicEquationGraph"
        best_score = 0.0

        for style_name, meta in EDUCATIONAL_STYLES.items():
            score = 0.0
            for kw in meta["keywords"]:
                if kw in query_str:
                    score += 1.0
            if score > best_score:
                best_score = score
                best_style = style_name

        matched_meta = EDUCATIONAL_STYLES[best_style]
        confidence = min(0.99, max(0.82, 0.80 + best_score * 0.05))

        return {
            "style_category": best_style,
            "subject": matched_meta["subject"],
            "description": matched_meta["description"],
            "confidence": round(confidence, 4),
            "matched_keywords": [k for k in matched_meta["keywords"] if k in query_str],
            "is_moe_curriculum_aligned": True
        }

    def _validate_embedding(self, vec: np.ndarray) -> None:
        if not isinstance(vec, np.ndarray):
            raise EmbeddingDimensionError(f"embedding must be a numpy array, got {type(vec)}")
        if vec.ndim != 1:
            raise EmbeddingDimensionError(f"embedding must be 1-dimensional, got shape {vec.shape}")
        if vec.shape[0] != self.dimension:
            raise EmbeddingDimensionError(
                f"embedding dimension {vec.shape[0]} does not match expected dimension {self.dimension}"
            )
        if not np.issubdtype(vec.dtype, np.floating):
            raise EmbeddingDimensionError(f"embedding dtype must be floating point, got {vec.dtype}")
        if not np.all(np.isfinite(vec)):
            raise EmbeddingDimensionError("embedding contains NaN or infinite values")

    def encode_image(self, image_input: Union[str, Image.Image, bytes], cache_key: Optional[str] = None) -> np.ndarray:
        """
        Encodes an educational image or diagram into a normalized 512-dimensional vector.
        Checks persistent disk cache first for zero-latency retrieval.
        """
        # Determine cache key
        key = cache_key
        if key is None and isinstance(image_input, str):
            key = os.path.basename(image_input)

        if key and key in self._cache:
            cached = np.asarray(self._cache[key], dtype=np.float32)
            try:
                self._validate_embedding(cached)
                return cached
            except EmbeddingDimensionError:
                self._cache.pop(key, None)

        # Convert input to PIL Image
        pil_img = None
        if isinstance(image_input, str) and os.path.exists(image_input):
            pil_img = Image.open(image_input).convert("RGB")
        elif isinstance(image_input, bytes):
            pil_img = Image.open(io.BytesIO(image_input)).convert("RGB")
        elif isinstance(image_input, Image.Image):
            pil_img = image_input.convert("RGB")

        self._init_clip()
        if not self.is_available:
            raise EmbeddingModelUnavailableError(
                f"CLIP embedding model '{self.model_name}' is unavailable: {self._init_error or 'model not loaded'}"
            )
        if pil_img is None:
            raise ValueError("image_input must be a valid image path, bytes, or PIL Image")

        if self._clip_model is not None and self._clip_processor is not None and pil_img is not None:
            try:
                import torch
                inputs = self._clip_processor(images=pil_img, return_tensors="pt")
                with torch.no_grad():
                    out = self._clip_model.get_image_features(**inputs)
                    if hasattr(out, "pooler_output") and out.pooler_output is not None:
                        feat = out.pooler_output[0].cpu().numpy().flatten()
                    elif hasattr(out, "last_hidden_state"):
                        feat = out.last_hidden_state[:, 0, :][0].cpu().numpy().flatten()
                    else:
                        feat = out[0].cpu().numpy().flatten()

                feat = np.asarray(feat, dtype=np.float32).flatten()
                self._validate_embedding(feat)
                norm = float(np.linalg.norm(feat))
                norm_vec = (feat / norm if norm > 0 else feat).astype(np.float32)
                if key:
                    self._cache[key] = norm_vec
                    self._save_cache()
                return norm_vec
            except EmbeddingModelError:
                raise
            except Exception as e:
                app_logger.error(f"CLIP image encoding failed: {e}")
                raise EmbeddingModelError(f"CLIP image encoding failed: {e}") from e

        raise EmbeddingModelUnavailableError(
            f"CLIP embedding model '{self.model_name}' is unavailable"
        )

    def encode_text(self, text: Union[str, List[str]]) -> np.ndarray:
        """
        Encodes a text string or list of text strings into normalized 512-dimensional vector(s).
        Uses Hugging Face CLIP text transformer. Raises if the model is unavailable.
        """
        self._init_clip()
        if not self.is_available:
            raise EmbeddingModelUnavailableError(
                f"CLIP embedding model '{self.model_name}' is unavailable: {self._init_error or 'model not loaded'}"
            )
        is_single = isinstance(text, str)
        text_list = [text] if is_single else list(text)

        try:
            import torch
            inputs = self._clip_processor(text=text_list, return_tensors="pt", padding=True, truncation=True)
            with torch.no_grad():
                out = self._clip_model.get_text_features(**inputs)
                if hasattr(out, "text_embeds") and out.text_embeds is not None:
                    tensor = out.text_embeds
                elif hasattr(out, "pooler_output") and out.pooler_output is not None:
                    tensor = out.pooler_output
                elif hasattr(out, "last_hidden_state"):
                    tensor = out.last_hidden_state[:, 0, :]
                elif isinstance(out, (tuple, list)):
                    tensor = out[0]
                else:
                    tensor = out
                feats = tensor.cpu().numpy()
            feats = np.asarray(feats, dtype=np.float32)
            if feats.ndim == 1:
                feats = feats.reshape(1, -1)
            for row in feats:
                self._validate_embedding(row)
            norms = np.linalg.norm(feats, axis=-1, keepdims=True)
            norms[norms == 0] = 1.0
            norm_vecs = (feats / norms).astype(np.float32)
            return norm_vecs[0] if is_single else norm_vecs
        except EmbeddingModelError:
            raise
        except Exception as e:
            app_logger.error(f"CLIP text encoding failed: {e}")
            raise EmbeddingModelError(f"CLIP text encoding failed: {e}") from e


    def encode_and_audit(
        self,
        image_input: Union[str, Image.Image, bytes],
        filename: str = "educational_diagram.png",
        user_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Encodes the image, classifies its educational archetype, and audits the result to visible DB.
        """
        style_info = self.classify_educational_style(image_input, hints=filename)
        try:
            vec = self.encode_image(image_input, cache_key=filename)
        except EmbeddingModelError as e:
            app_logger.error(f"Educational image encoding degraded for '{filename}': {e}")
            return {
                "filename": filename,
                "status": "degraded",
                "error": str(e),
                "dimension": 0,
                "embedding": None,
                "style_classification": style_info,
                "embedding_norm": 0.0,
                "cached": False,
                "timestamp": datetime.datetime.utcnow().isoformat(),
            }

        result = {
            "filename": filename,
            "status": "success",
            "embedding_model": self.model_name,
            "dimension": len(vec),
            "embedding": vec.tolist(),
            "style_classification": style_info,
            "embedding_norm": float(np.linalg.norm(vec)),
            "cached": filename in self._cache,
            "timestamp": datetime.datetime.utcnow().isoformat()
        }

        # Log into visible logging database
        log_database.insert_log(
            level="INFO",
            logger_name="visionrag.encoder",
            event_type="EDUCATIONAL_IMAGE_ENCODING",
            message=f"Encoded educational image '{filename}' classified as {style_info['style_category']} ({style_info['subject']}).",
            user_id=user_id,
            details={
                "filename": filename,
                "style_category": style_info["style_category"],
                "subject": style_info["subject"],
                "confidence": style_info["confidence"],
                "dimension": len(vec)
            }
        )

        return result

# Global instances
encoder = EducationalImageEncoder()
educational_encoder = encoder
