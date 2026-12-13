# Bobi.Studio audio service

*[Version française](README.md)*

Orchestrator side of the [audio console](https://github.com/bob-integration/bobistudio-plugin-audio_console).
Submodule of [bobi.studio](https://github.com/bob-integration/bobistudio), mounted at `services/audio/`.
The console runs in its container; this service holds what must live in the orchestrator.

## What it does

- **Audio follow video**: follows the mixers and opens or closes console strips.
- **Fader start**: a fader that opens triggers a macro, for example starting a player.
- **Tool memories**: shared and personal libraries, a clipboard per operator.
- **Operator views**: monitoring, layouts, selection, also read by the control surfaces.
- **Layouts and synoptic**: each operator's arrangement is kept by the orchestrator.
- **Libraries**: favourites, tags, folders, shares.
- **Third-party plugins**: LV2, CLAP and VST3 library distributed to the nodes, and their native
  interfaces. Managed in Settings › Signal › Audio plugins.

## Without this service

The orchestrator runs without it: every call imports it on demand and, when it is missing, the
feature is simply absent. The console itself needs it.

## License

GNU GPL v3 or later — see `LICENSE`.
