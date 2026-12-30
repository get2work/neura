"""``python -m qwen_proxy`` runs the Neura CLI under its legacy name."""

from .cli import main

raise SystemExit(main())
