"""
Isolated API Resilience Workflow Builder package.

This module intentionally lives outside ``src/self_healing_api/`` so the core
package and existing Control Center dashboard remain completely untouched.
It consumes existing ``self_healing_api`` public APIs via safe adapters.
"""

from __future__ import annotations

__all__ = ["__version__"]
__version__ = "0.1.0"
