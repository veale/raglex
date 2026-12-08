"""Pluggable document-format parsers (markup family → text + segments + edges).

Importing the package registers the built-in parsers. Add a format = a module that
calls ``register(name, parser)``.
"""

from . import (  # noqa: F401  (register on import)
    akoma_ntoso,
    bwb,
    clml_xml,
    coe_treaty_pdf,
    eisb_html,
    eisb_xml,
    ep_factsheet,
    ep_resolution,
    eurlex_html,
    dila_xml,
    formex,
    frl_html,
    gii_xml,
    govuk_govspeak,
    hklm_xml,
    hudoc_html,
    jats,
    lawmaker_html,
    ldml_de,
    legifrance_json,
    lims_xml,
    nz_pco_xml,
    rechtspraak_xml,
    rii_xml,
    rtf,
    uk_cpr_html,
)
from .base import ParsedDoc, available, parse, register

__all__ = ["ParsedDoc", "available", "parse", "register"]
