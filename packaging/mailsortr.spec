# PyInstaller recipe for MailSortr AI.
# Recette PyInstaller pour MailSortr AI.
#
# Build from the repository root / Build depuis la racine du dépôt :
#   pyinstaller packaging/mailsortr.spec --noconfirm --clean
#
# Result: the folder dist/mailsortr/ . For a single file, set MAILSORTR_ONEFILE=1 first.
# Résultat : le dossier dist/mailsortr/ . Pour un fichier unique, définir MAILSORTR_ONEFILE=1 avant.

import os
import sys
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

# Windows extensions such as cryptography's _rust may need the stable ABI DLLs.
# Sous Windows, des extensions comme _rust de cryptography peuvent nécessiter les DLL de l'ABI stable.
binaries = []
if sys.platform == "win32":
    python_dir = Path(sys.base_prefix)
    for name in ("python3.dll", "python3t.dll"):
        for folder in (python_dir, python_dir / "abi3t-compat"):
            dll = folder / name
            if dll.is_file():
                binaries.append((str(dll), "."))
                break

# If `selfcheck` or a first launch reports a missing module, add its name here.
# Si `selfcheck` ou un premier lancement signale un module manquant, ajouter son nom ici.
hiddenimports = ["google_auth_httplib2", "google.oauth2.credentials"]

a = Analysis(
    [str(ROOT / "packaging" / "entry.py")],
    pathex=[str(ROOT / "src")],
    binaries=binaries,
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
