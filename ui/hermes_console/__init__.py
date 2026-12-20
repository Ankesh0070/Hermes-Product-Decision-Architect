"""Hermes operator console: the Streamlit front end of the Hermes API.

Layout (the first three modules never import Streamlit, so they are plain-Python testable):
  client.py     HTTP client for the API, with error classification and a pluggable transport
  identity.py   who the API says the signed-in operator is (from GET /me) and what they may do
  pages.py      the page registry: title, permission, where the page file lives
  format.py     pure view-model helpers (numbers, gate explanations, table rows, metrics summary)
  auth.py       sign-in / sign-out / session handling (Streamlit)
  components.py loading / empty / error / permission-denied states and the pager (Streamlit)
  renderers.py  shared renderers: evidence, calculation, contradictions, intelligence (Streamlit)
  views/        one module per page, each with render()
"""
