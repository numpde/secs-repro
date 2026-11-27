from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray


Float64Array = NDArray[np.float64]


@dataclass(frozen=True)
class SourceSpectrum:
    ppm: Float64Array
    intensities: Float64Array


@dataclass(frozen=True)
class DecodedSpectrum:
    """Source-domain arrays and the processing facts that produced them."""

    spectrum: SourceSpectrum
    from_fid: bool = False
    magnitude: bool = False
