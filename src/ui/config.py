"""Configuración visual y de identidad neutra centralizada (CP 7.7)."""

from __future__ import annotations

APP_TITLE = "Litoral Macro — Tablero de Comando"
APP_SUBTITLE = "Plataforma cuantitativa macro-financiera argentina · 100% determinística (0 tokens)"
APP_FOOTER = "Litoral Macro · Información técnica con fines analíticos; no constituye recomendación personalizada de inversión."
PAGE_ICON = "📊"

PALETTE = {
    "primary": "#1F3A52",
    "secondary": "#2E6F95",
    "accent": "#008080",
    "muted": "#6C757D",
    "bg_card": "#F4F6F8",
    "VERDE": "#1B9E77",
    "VERDE CON CAUTELA": "#B8860B",
    "AMARILLO": "#D99B00",
    "ROJO": "#D95F02",
    "SIN_DATO": "#6C757D",
}

PROFILE_DISPLAY_NAMES = {
    "Pesos Conservador": "Táctico / Carry en Pesos",
    "Conservador": "Conservador",
    "Moderado": "Moderado",
    "Agresivo": "Agresivo",
}

VIEW_PRESETS = [
    "Mesa Financiera",
    "CFO / Tesorería PyME",
    "Macro & Deuda",
    "Auditoría",
]

CURRENCY_MODES = [
    "USD MEP",
    "USD A3500",
    "ARS Real CER",
    "ARS Nominal",
]

DISCLAIMER_EXPLORATORY_FRONTIER = "Exploratoria / In-Sample — No constituye recomendación ex-ante"
