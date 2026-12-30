"""The one port every test in the main process builds the UI for.

NiceGUI has one app per process, and its Host guard is installed with the port of whichever test
builds it first. A test with a port of its own turns every later request into a 403.
"""

PORT = 45871
