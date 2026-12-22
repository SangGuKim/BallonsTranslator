from __future__ import annotations

from typing import Callable

import numpy as np

from ballontranslator.utils.config import pcfg
from ballontranslator.utils.textblock_mask import canny_flood, connected_canny_flood, existing_mask


def get_maskseg_method() -> Callable[..., tuple[np.ndarray, np.ndarray, dict]]:
    # Flat-background filling is a rectangle-only action; block inpainting
    # still needs the ordinary text segmentation method.
    methods = (canny_flood, connected_canny_flood, existing_mask)
    method = pcfg.drawpanel.rectool_method
    return methods[method] if 0 <= method < len(methods) else canny_flood
