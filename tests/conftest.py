"""
Pytest configuration for Mycelium test suite.
Sets single-threaded BLAS defaults before torch/transformers load on Windows.
"""

import os

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
