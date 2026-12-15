"""Host resident SECS science with one private input session per SDK analysis."""

from dataclasses import MISSING, asdict, dataclass, fields
import math
import os
from pathlib import Path
import tomllib

from nmr_input.access import SourceAccess
from nmr_input.errors import InputReadError, SpectrumReadError
from nmr_input.inspection import InspectionIssue, Inventory
from nmr_input.refs import SourceRef
import provider_core.scientific as sdk
from provider_core.startup_file import read_startup_file
from provider_core.upload_file import UploadFileSet

from secs_inference.provider.configuration_error import ConfigurationError
from secs_inference.provider.execution_mode import mock_flags
from secs_inference.provider.input_operations import SelectedRepresentation
from secs_inference.provider.input_rejection import InputPreparationRejected, PreparationRejection
from secs_inference.provider.outcomes import AnalysisOutcome, NO_STARTING_CANDIDATES_MESSAGE
from secs_inference.provider.result_codec import ResultCodec


@dataclass(frozen=True, slots=True)
class ScientificWorkerConfig:
    checkpoint_directory: str
    molformer_lock: str
    device: str = "cuda:0"
    compute_dtype: str = "bfloat16"
    smiles_batch_size: int = 256
    initial_population_size: int = 512
    neighbours: int = 100000
    threads: int = 8
    population_size: int = 512
    offspring_size: int = 1024
    max_generations: int = 10
    seed: int = 42

    def __post_init__(self):
        for name in ("checkpoint_directory", "molformer_lock", "device"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise ConfigurationError(t"Worker setting {name=} must be a nonempty string")
        for name in ("checkpoint_directory", "molformer_lock"):
            if not Path(getattr(self, name)).is_absolute():
                raise ConfigurationError(t"Worker setting {name=} must be an absolute path inside the scientific worker")
        for name in ("smiles_batch_size", "initial_population_size", "neighbours", "threads",
                     "population_size", "offspring_size", "max_generations"):
            if type(getattr(self, name)) is not int or getattr(self, name) <= 0:
                raise ConfigurationError(t"Worker setting {name=} must be a positive integer")
        if not isinstance(self.compute_dtype, str) or self.compute_dtype not in {"float32", "bfloat16"}:
            raise ConfigurationError("Worker compute_dtype must be float32 or bfloat16")
        if type(self.seed) is not int or self.seed < 0:
            raise ConfigurationError("Worker seed must be a nonnegative integer")


@dataclass(frozen=True, slots=True)
class InspectInput:
    files: UploadFileSet
    attempt_ref: str
    source: SourceRef


@dataclass(frozen=True, slots=True)
class InspectionResult:
    value: Inventory | InspectionIssue


@dataclass(frozen=True, slots=True)
class PrepareInput:
    files: UploadFileSet
    attempt_ref: str
    selection: SelectedRepresentation


@dataclass(frozen=True, slots=True)
class PreparationResult:
    rejection: PreparationRejection | None


class SecsJobAnalysis(sdk.Analysis["SecsContribution"]):
    """Keep discovered identities and prepared arrays within one SDK analysis."""

    def initialize(self) -> None:
        from secs_inference.provider.input_adapter import InputAdapter

        self.input_adapter = InputAdapter()
        self.prepared = None

    def close(self) -> None:
        self.prepared = None
        self.input_adapter = None


def _new_source_access(snapshots, directory):
    return SourceAccess(snapshots, directory)


def source_staging_bytes():
    """Read the native reader's staging allowance without opening source files."""
    return _new_source_access({}, Path("/tmp")).max_scope_bytes


def _source_access(files):
    snapshots = files.read()
    return _new_source_access({ref: snapshot.data for ref, snapshot in snapshots.items()}, Path(files.directory))


class SecsContribution(sdk.Contribution):
    """Load the resident model once and consume each analysis input once."""

    analysis_type = SecsJobAnalysis

    def __init__(self, config: ScientificWorkerConfig):
        super().__init__()
        self.config = config
        self.inference = self.candidates = None

    def initialize(self, *, assets: sdk.AssetAccess) -> None:
        import faiss
        import torch
        from secs.elucidation import FaissCandidateSource
        from secs_inference.model import SecsInference

        faiss.omp_set_num_threads(self.config.threads)
        torch.set_num_threads(self.config.threads)
        root = Path(self.config.checkpoint_directory)
        self.inference = SecsInference.load(
            root / "manifest.json", molformer_lock=self.config.molformer_lock,
            device=self.config.device, compute_dtype={"float32": torch.float32, "bfloat16": torch.bfloat16}[self.config.compute_dtype],
            smiles_batch_size=self.config.smiles_batch_size,
        )
        self.candidates = FaissCandidateSource.from_files(
            root / "candidates/smiles.faiss", root / "candidates/candidates.parquet",
            n_neighbours=self.config.neighbours,
        )

    def close(self) -> None:
        self.inference = self.candidates = None

    @sdk.operation()
    def inspect_input(self, *, analysis: SecsJobAnalysis, request: InspectInput) -> InspectionResult:
        if analysis.prepared is not None:
            raise RuntimeError("Cannot inspect SECS input: this analysis owns an unconsumed prepared spectrum")
        access = _source_access(request.files)
        try:
            return InspectionResult(analysis.input_adapter.inputs.discover(access, request.attempt_ref, request.source))
        except (InputReadError, SpectrumReadError) as error:
            return InspectionResult(InspectionIssue(request.source, error))

    @sdk.operation()
    def prepare_input(self, *, analysis: SecsJobAnalysis, request: PrepareInput) -> PreparationResult:
        if analysis.prepared is not None:
            raise RuntimeError("Cannot prepare SECS input: this analysis owns an unconsumed prepared spectrum")
        access = _source_access(request.files)
        try:
            prepared = analysis.input_adapter.prepare(access, request.attempt_ref, request.selection)
        except InputPreparationRejected as error:
            return PreparationResult(error.rejection)
        prepared.values.flags.writeable = False
        analysis.prepared = prepared
        return PreparationResult(None)

    @sdk.operation(result_codec=ResultCodec("secs.elucidation.analysis.v1"))
    def execute_prepared(self, *, analysis: SecsJobAnalysis) -> dict:
        prepared = analysis.prepared
        if prepared is None:
            raise RuntimeError("Cannot execute SECS: this analysis has no unconsumed prepared spectrum")
        analysis.prepared = None
        result = self._execute(prepared, prepared.formula)
        outcome = (AnalysisOutcome.NO_STARTING_CANDIDATES
                   if result["search"]["outcome"] == AnalysisOutcome.NO_STARTING_CANDIDATES
                   else AnalysisOutcome.ANALYSED)
        return {"outcome": outcome.value, "analysis": result}

    def _execute(self, prepared, formula):
        """Search the exact admitted in-memory input without reopening sources."""
        from secs.elucidation import GraphGAOptimizer
        from secs_inference.elucidation import SecsElucidator
        from secs_inference.spectra.secs import SECS_PPM_FROM, SECS_PPM_TO, SECS_SPECTRUM_POINTS

        optimizer = GraphGAOptimizer(
            population_size=self.config.population_size, offspring_size=self.config.offspring_size,
            max_generations=self.config.max_generations, seed=self.config.seed,
        )
        elucidator = SecsElucidator(self.inference, self.candidates, optimizer,
                                  initial_population_size=self.config.initial_population_size)
        result = elucidator.elucidate(prepared.values, formula)
        # This provider's canonical JSON excludes floating-point numbers. Scientific
        # decimal values travel as text; counts and discrete settings stay integers.
        if result.optimization is None:
            candidates = []
            search = {
                "outcome": AnalysisOutcome.NO_STARTING_CANDIDATES.value, "generations": 0, "evaluated": 0,
                "explanation": NO_STARTING_CANDIDATES_MESSAGE,
            }
        else:
            if not result.optimization.population:
                raise RuntimeError("Cannot produce an elucidation result: Graph GA returned an empty population after receiving starting candidates")
            candidates = []
            for smiles, score in result.optimization.population:
                score = float(score)
                if not math.isfinite(score):
                    raise RuntimeError("Cannot rank the elucidation candidates: Graph GA returned a nonfinite score")
                candidates.append({"smiles": smiles, "score": str(score)})
            search = {"outcome": "optimized", "generations": result.optimization.generations, "evaluated": result.optimization.n_evaluated}
        retrieval = {"starting_candidates": len(result.proposal.smiles)}
        if result.proposal.retrieval is not None:
            retrieval.update(asdict(result.proposal.retrieval))
        return {
            "candidates": candidates,
            "retrieval": retrieval,
            "search": {**search, "optimizer": "graph_ga",
                       "initial_population_size": self.config.initial_population_size,
                       "population_size": self.config.population_size, "offspring_size": self.config.offspring_size,
                       "max_generations": self.config.max_generations, "seed": self.config.seed},
            "preparation": {"operation": "SECS resampling and min-max normalization",
                            "ppm_from": str(SECS_PPM_FROM), "ppm_to": str(SECS_PPM_TO), "points": SECS_SPECTRUM_POINTS,
                            "representation_id": prepared.representation_id,
                            "from_fid": prepared.from_fid, "magnitude": prepared.magnitude,
                            "sources": [asdict(source) for source in prepared.sources]},
            "inference": {"device": self.config.device, "compute_dtype": self.config.compute_dtype,
                          "smiles_batch_size": self.config.smiles_batch_size, "retrieval_neighbours": self.config.neighbours},
        }


class MockIndexContribution(SecsContribution):
    """Use the real checkpoint and the fixed eight-molecule demonstration index."""

    def initialize(self, *, assets: sdk.AssetAccess) -> None:
        import faiss
        import numpy as np
        import torch
        from secs.elucidation import FaissCandidateSource
        from secs.utils.elucidation import smiles_to_molecular_formula
        from secs_inference.model import SecsInference

        faiss.omp_set_num_threads(2)
        torch.set_num_threads(2)
        self.inference = SecsInference.load(
            "/checkpoint/manifest.json", molformer_lock="/input/molformer.lock.toml",
            device="cpu", compute_dtype=torch.float32, smiles_batch_size=8,
        )
        smiles = ["NCc1ccc(Cl)cc1", "NCc1cc(Cl)ccc1", "NCc1ccccc1Cl", "CNc1ccc(Cl)cc1",
                  "Cc1cc(Cl)ccc1N", "CCO", "CCC", "CCN"]
        embeddings = self.inference.embed_smiles(smiles).copy()
        faiss.normalize_L2(embeddings)
        index = faiss.IndexFlatIP(embeddings.shape[1])
        index.add(embeddings)
        self.candidates = FaissCandidateSource(
            index, np.array(smiles), np.array([smiles_to_molecular_formula(item) for item in smiles]),
            n_neighbours=8,
        )


def _configuration(*, mock_index):
    raw = read_startup_file(Path("/run/config/worker/worker.toml"), maximum_bytes=65536)
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ConfigurationError("Worker configuration must be UTF-8 text with valid TOML syntax") from error
    if document.pop("mock_runner", False) is not False:
        raise ConfigurationError("The scientific contribution cannot run as a mock runner")
    if document.pop("mock_index", False) is not mock_index:
        raise ConfigurationError("The scientific contribution mode differs from the selected worker configuration")
    if mock_index:
        if document != {"device": "cpu"}:
            raise ConfigurationError("Mock index configuration requires CPU and its fixed search settings")
        config = ScientificWorkerConfig(
            "/checkpoint", "/input/molformer.lock.toml", device="cpu", compute_dtype="float32",
            smiles_batch_size=8, threads=2, neighbours=8, initial_population_size=8,
            population_size=8, offspring_size=8, max_generations=1,
        )
    else:
        try:
            config = ScientificWorkerConfig(**document)
        except TypeError as error:
            settings = fields(ScientificWorkerConfig)
            required = tuple(setting.name for setting in settings if setting.default is MISSING)
            allowed = tuple(setting.name for setting in settings)
            raise ConfigurationError(t"Worker configuration requires {required=}; supported fields are {allowed=}") from error
    if config.device != os.environ.get("SECS_WORKER_DEVICE"):
        raise ConfigurationError("Cannot start scientific worker: its configured device differs from the selected hardware grant")
    return config


def construct(*, startup: dict) -> SecsContribution:
    """Admit full-science configuration in the original offline child."""
    return SecsContribution(_configuration(mock_index=False))


def construct_mock_index(*, startup: dict) -> MockIndexContribution:
    """Admit the selected demonstration-index deployment in the offline child."""
    return MockIndexContribution(_configuration(mock_index=True))


def selected_contribution(*, mock_index, mock_runner):
    """Select the same SDK type and constructor for admission and real startup."""
    if mock_runner:
        from secs_inference.provider.mock_runner import MockRunner, construct as construct_mock_runner
        return MockRunner, construct_mock_runner
    if mock_index:
        return MockIndexContribution, construct_mock_index
    return SecsContribution, construct


def check_configuration():
    """Admit mounted worker settings without calling scientific initialize()."""
    index, runner = mock_flags(os.environ)
    _, constructor = selected_contribution(mock_index=index, mock_runner=runner)
    contribution = constructor(startup={})
    if not runner:
        # Check the small startup references through the SDK reader under this
        # service's actual UID. Model bytes and their verification remain owned
        # by scientific initialize(), not by a duplicate preflight loader.
        read_startup_file(Path(contribution.config.checkpoint_directory) / "manifest.json", maximum_bytes=65536)
        read_startup_file(Path(contribution.config.molformer_lock), maximum_bytes=65536)
