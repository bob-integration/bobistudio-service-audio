# Service audio de Bobi.Studio

*[English version](README.en.md)*

Partie orchestrateur de la [console audio](https://github.com/bob-integration/bobistudio-plugin-audio_console).
Sous-module de [bobi.studio](https://github.com/bob-integration/bobistudio), monté sur `services/audio/`.
La console tourne dans son conteneur ; ce service porte ce qui doit vivre dans l'orchestrateur.

## Ce que ça fait

- **Audio suit la vidéo** : suit les mélangeurs et ouvre ou ferme les tranches de la console.
- **Fader start** : un fader qui s'ouvre déclenche une macro, par exemple lancer un lecteur.
- **Mémoires d'outil** : bibliothèques communes et personnelles, presse-papier par opérateur.
- **Vues d'opérateur** : monitoring, répartitions, sélection, lues aussi par les surfaces de contrôle.
- **Dispositions et synoptique** : la mise en page de chaque opérateur est gardée par l'orchestrateur.
- **Bibliothèques** : favoris, étiquettes, dossiers, partages.
- **Plugins tiers** : bibliothèque LV2, CLAP et VST3 distribuée aux nœuds, et leurs interfaces natives.
  Se gère dans Réglages › Signal › Plugins audio.

## Sans ce service

L'orchestrateur tourne sans lui : chaque appel l'importe à la demande et, s'il manque, la fonction
est simplement absente. La console, elle, a besoin de lui.

## Licence

GNU GPL v3 ou ultérieure — voir `LICENSE`.
