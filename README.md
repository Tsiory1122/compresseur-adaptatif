# Compresseur adaptatif → `.bin`

Interface graphique qui choisit automatiquement le meilleur algorithme de compression
pour chaque fichier, vise une taille cible (30 % par défaut) et enregistre le résultat
dans un conteneur `.bin` (en-tête JSON + données). Le fichier peut ensuite être
restauré ou extrait depuis l'interface.

## Algorithmes utilisés

Le meilleur codec est appliqué automatiquement selon le type détecté :

| Type | Algorithme | Remarque |
|---|---|---|
| Texte | meilleur codec sans perte parmi xz, bzip2, Brotli, LZ4, 7-Zip | restauration bit-à-bit identique |
| Image | **AVIF** | repli JPEG-XL / PNG-8 si l'AVIF échoue ; DjVu si `cjb2`/`ddjvu` sont installés |
| Audio | **Opus** | comparaison interne avec AC-3, WMA, DTS, AMR, FLAC |
| Vidéo | **H.265 + Opus** (2 passes, `-tune ssim`) | audio au débit minimal gardant son PSNR, tout le reste du budget va à l'image ; SSIM ≥ 0,96 mesuré sur la vidéo entière |

Pour chaque candidat, le programme calcule **MAE**, **MSE**, **PSNR** et **SSIM**
(selon le type), vérifie la taille cible et garde le meilleur compromis.

## Interface

- Thème clair, colonne de gauche défilante.
- Bouton **▶ Compresser en .bin** toujours visible en haut.
- Réglages réduits : cible (%), PSNR audio minimal, SSIM minimal.
- Journal coloré et carte « Dernier résultat » avec taille, SSIM, PSNR, MAE, MSE et durée.
- Raccourcis : `Ctrl+O` fichier, `Ctrl+D` dossier, `Ctrl+L` effacer, `Ctrl+Entrée` compresser.

### Captures d'écran

![Interface — capture 1](screenshots/interface-1.png)

![Interface — capture 2](screenshots/interface-2.png)

![Interface — capture 3](screenshots/interface-3.png)

## Utilisation

```bash
# Le script bascule automatiquement sur le venv fourni s'il est présent.
python3 exam.py
# ou
media_env/bin/python exam.py
```

1. Choisir un fichier ou un dossier.
2. Ajuster si besoin la cible et les seuils de qualité.
3. Cliquer sur **▶ Compresser en .bin**.

Le résultat est écrit à côté du fichier source (`<nom>.bin`, ou `compresse_bin/`
pour un dossier). Le bouton **↺ Décompresser** restaure le fichier texte sans perte
ou extrait la payload des formats avec perte.

## Dépendances

- Python 3 + `numpy`, `Pillow` (avec support AVIF)
- Optionnels : `scikit-image`, `brotli`, `lz4`, `pillow-jxl`, `7z`, `cjb2`/`c44`/`ddjvu`
- `ffmpeg` et `ffprobe` dans le `PATH` (audio/vidéo)

Installation rapide :

```bash
python -m pip install numpy pillow scikit-image brotli lz4
```

## Format du conteneur

`CMB1` + taille de l'en-tête (uint32 big-endian) + en-tête JSON UTF-8 + payload.
L'en-tête contient le nom d'origine, le type, le codec, l'extension de la payload,
les tailles et les métriques de qualité.
