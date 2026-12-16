# PyInstaller recipe for MailSortr AI.
# Recette PyInstaller pour MailSortr AI.
#
# Build from the repository root / Build depuis la racine du dépôt :
#   pyinstaller packaging/mailsortr.spec --noconfirm --clean
#
# Result: the folder dist/mailsortr/ . For a single file, set MAILSORTR_ONEFILE=1 first.
# Résultat : le dossier dist/mailsortr/ . Pour un fichier unique, définir MAILSORTR_ONEFILE=1 avant.

import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files

ROOT = Path(SPECPATH).parent
ONEFILE = os.environ.get("MAILSORTR_ONEFILE") == "1"

# Files that must travel with the program. / Fichiers qui doivent voyager avec le programme.
datas = [(str(ROOT / "src" / "mailsortr" / "web" / "static"), "mailsortr/web/static")]
# Description of the Gmail API, used offline by the Google client.
# Description de l'API Gmail, utilisée hors ligne par le client Google.
datas += collect_data_files("googleapiclient", includes=["discovery_cache/documents/gmail.v1.json"])
datas += collect_data_files("certifi")

# If `selfcheck` or a first launch reports a missing module, add its name here.
# Si `selfcheck` ou un premier lancement signale un module manquant, ajouter son nom ici.
hiddenimports = ["google_auth_httplib2", "google.oauth2.credentials"]

a = Analysis(
    [str(ROOT / "packaging" / "entry.py")],
    pathex=[str(ROOT / "src")],
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["tkinter", "pytest"],
)
pyz = PYZ(a.pure)

if ONEFILE:
    exe = EXE(
        pyz, a.scripts, a.binaries, a.datas, [],
        name="mailsortr",
        console=True,  # visible terminal: errors and the page address are shown / terminal visible : erreurs et adresse de la page affichées
        upx=False,
    )
else:
    exe = EXE(
        pyz, a.scripts, [],
        exclude_binaries=True,
        name="mailsortr",
        console=True,
        upx=False,
    )
    coll = COLLECT(exe, a.binaries, a.datas, name="mailsortr", upx=False)