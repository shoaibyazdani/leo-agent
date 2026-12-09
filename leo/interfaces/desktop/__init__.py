"""Desktop renderer surface (LEO Agent) served by the FastAPI app.

Static HTML/CSS/ES-module assets for the Electron renderer live in
``assets/`` next to this file; :mod:`leo.interfaces.desktop.routes` mounts
them at ``/desktop``. Nothing here imports the router: the route module is
loaded explicitly by the API composition root.
"""
