"""Template repository, Nova Lite field mapping and the approved-record feedback loop.

Off unless SIGCARE_TEMPLATES_ENABLED=true; see docs/TEMPLATES_AND_FEEDBACK.md.
"""
from .engine import TemplateEngine, TemplateMatch, check_configuration, get_engine, reset_engine

__all__ = ['TemplateEngine', 'TemplateMatch', 'check_configuration', 'get_engine', 'reset_engine']
