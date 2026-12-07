"""A planner that returns whatever it was given.

It is given nothing by default, so a fixed run plans no checkpoints. Kept because a
fixed plan is the right thing for a reproducibility run or a test that needs a known
answer, and because it makes the ``CheckpointPlanner`` seam concrete with something trivial.
"""

from __future__ import annotations

from collections.abc import Sequence

from readie_pipeline.corpus.models import Corpus
from readie_pipeline.metadata.models import Metadata
from readie_pipeline.planning.ports import Budget, CheckpointPlan

CHECKPOINT_SETS: tuple[tuple[str, ...], ...] = (
    ("numpy", "numpy.linalg"),
    (
        "boto3",
        "gensim",
        "gensim.corpora",
        "gensim.models",
        "gensim.models.doc2vec",
        "gensim.models.phrases",
        "numpy",
        "numpy.linalg",
        "pandas",
        "pandas.api.types",
        "pandas.plotting",
        "pandas.tseries.offsets",
        "pyarrow",
        "requests",
        "scipy.interpolate",
        "scipy.linalg",
        "scipy.ndimage",
        "scipy.sparse",
        "scipy.sparse.csgraph",
        "scipy.spatial.distance",
        "scipy.stats",
        "xml.etree.ElementTree",
    ),
    (
        "PIL.Image",
        "numpy",
        "numpy.linalg",
        "sympy",
        "torch",
        "torch.utils.data",
        "transformers",
        "xml.etree.ElementTree",
    ),
    (
        "numpy",
        "numpy.linalg",
        "pandas",
        "pandas.api.types",
        "pandas.plotting",
        "pandas.tseries.offsets",
        "pyarrow",
        "scipy.interpolate",
        "scipy.linalg",
        "scipy.ndimage",
        "scipy.sparse",
        "scipy.sparse.csgraph",
        "scipy.spatial.distance",
        "scipy.stats",
        "sklearn.naive_bayes",
        "sklearn.preprocessing",
        "sklearn.utils",
    ),
    (
        "PIL.Image",
        "matplotlib.colors",
        "matplotlib.patches",
        "matplotlib.path",
        "matplotlib.pyplot",
        "mpl_toolkits.mplot3d",
        "numpy",
        "numpy.linalg",
        "skimage.data",
        "skimage.exposure",
        "xml.etree.ElementTree",
    ),
    (
        "numpy",
        "numpy.linalg",
        "pandas",
        "pandas.api.types",
        "pandas.plotting",
        "pandas.tseries.offsets",
        "pyarrow",
    ),
    (
        "PIL.Image",
        "matplotlib.colors",
        "matplotlib.patches",
        "matplotlib.path",
        "matplotlib.pyplot",
        "mpl_toolkits.mplot3d",
        "numpy",
        "numpy.linalg",
        "pandas",
        "pandas.api.types",
        "pandas.plotting",
        "pandas.tseries.offsets",
        "pyarrow",
        "scipy.interpolate",
        "scipy.linalg",
        "scipy.ndimage",
        "scipy.sparse",
        "scipy.sparse.csgraph",
        "scipy.spatial.distance",
        "scipy.stats",
        "sklearn.preprocessing",
        "sklearn.utils",
        "xml.etree.ElementTree",
    ),
    (
        "networkx",
        "networkx.algorithms.bipartite",
        "networkx.algorithms.community",
        "xml.etree.ElementTree",
    ),
    (
        "PIL.Image",
        "matplotlib.colors",
        "matplotlib.patches",
        "matplotlib.path",
        "matplotlib.pyplot",
        "mpl_toolkits.mplot3d",
        "numpy",
        "numpy.linalg",
        "pandas",
        "pandas.api.types",
        "pandas.plotting",
        "pandas.tseries.offsets",
        "pyarrow",
        "xml.etree.ElementTree",
    ),
    ("numpy", "numpy.linalg", "requests", "spacy", "spacy.matcher", "torch", "torch.utils.data"),
    (
        "PIL.Image",
        "PIL.ImageDraw",
        "PIL.ImageFilter",
        "PIL.ImageFont",
        "PIL.ImageOps",
        "boto3",
        "datasets",
        "numpy",
        "numpy.linalg",
        "pandas",
        "pandas.api.types",
        "pandas.plotting",
        "pandas.tseries.offsets",
        "pyarrow",
        "requests",
        "scipy.interpolate",
        "scipy.linalg",
        "scipy.ndimage",
        "scipy.sparse",
        "scipy.sparse.csgraph",
        "scipy.spatial.distance",
        "scipy.stats",
        "sentence_transformers.SentenceTransformer",
        "sentence_transformers.util",
        "sklearn.metrics",
        "sklearn.metrics.pairwise",
        "sklearn.preprocessing",
        "sklearn.utils",
        "sympy",
        "torch",
        "torch.utils.data",
        "torchvision.transforms",
        "transformers",
        "xml.etree.ElementTree",
    ),
    (
        "PIL.Image",
        "matplotlib.colors",
        "matplotlib.patches",
        "matplotlib.path",
        "matplotlib.pyplot",
        "mpl_toolkits.mplot3d",
        "numpy",
        "numpy.linalg",
        "pandas",
        "pandas.api.types",
        "pandas.plotting",
        "pandas.tseries.offsets",
        "pyarrow",
        "scipy.cluster.hierarchy",
        "scipy.interpolate",
        "scipy.linalg",
        "scipy.ndimage",
        "scipy.sparse",
        "scipy.sparse.csgraph",
        "scipy.spatial.distance",
        "scipy.stats",
        "seaborn",
        "xml.etree.ElementTree",
    ),
    (
        "PIL.Image",
        "matplotlib.colors",
        "matplotlib.patches",
        "matplotlib.path",
        "matplotlib.pyplot",
        "mpl_toolkits.mplot3d",
        "networkx",
        "networkx.algorithms.bipartite",
        "networkx.algorithms.community",
        "numpy",
        "numpy.linalg",
        "xml.etree.ElementTree",
    ),
    (
        "numpy",
        "numpy.linalg",
        "pandas",
        "pandas.api.types",
        "pandas.plotting",
        "pandas.tseries.offsets",
        "pyarrow",
        "scipy.interpolate",
        "scipy.linalg",
        "scipy.ndimage",
        "scipy.sparse",
        "scipy.sparse.csgraph",
        "scipy.spatial.distance",
        "scipy.stats",
        "sklearn.covariance",
        "sklearn.datasets",
        "sklearn.discriminant_analysis",
        "sklearn.feature_extraction",
        "sklearn.feature_extraction.text",
        "sklearn.linear_model",
        "sklearn.metrics",
        "sklearn.metrics.pairwise",
        "sklearn.model_selection",
        "sklearn.preprocessing",
        "sklearn.svm",
        "sklearn.utils",
    ),
    ("numpy", "numpy.linalg", "scipy.linalg", "scipy.ndimage", "scipy.sparse"),
)


class FixedPlanner:
    """Returns a plan supplied at construction."""

    # List of request tuples e.g. (("pandas", "numpy"), ...)
    DEFAULT: tuple[tuple[str, ...], ...] = CHECKPOINT_SETS

    def __init__(self, sets: Sequence[Sequence[str]] | None = None) -> None:
        self._sets = tuple(tuple(s) for s in (sets if sets is not None else self.DEFAULT))

    def plan(self, corpus: Corpus, metadata: Metadata, budget: Budget) -> Sequence[CheckpointPlan]:
        """Return the configured sets, scored against the corpus.

        Scored even though it did not choose them: a fixed plan and a computed
        one are then comparable on the same numbers, which is the only way to
        tell whether the computed one is actually better.
        """
        plans = []
        for imports in self._sets[: budget.max_checkpoints]:
            wanted = set(imports)
            resolved_per_request = [metadata.resolve_imports(r.imports) for r in corpus]
            served = sum(1 for resolved in resolved_per_request if wanted & resolved)
            saved = sum(
                metadata.import_time(name)
                for resolved in resolved_per_request
                for name in wanted & resolved
            )
            plans.append(
                CheckpointPlan(
                    imports=imports,
                    requests_served=served,
                    seconds_saved=saved,
                    # Memory, not disk -- see GreedyPlanner._size_mb.
                    size_mb=sum(metadata.memory_size_mb(name) for name in imports),
                )
            )
        return plans
