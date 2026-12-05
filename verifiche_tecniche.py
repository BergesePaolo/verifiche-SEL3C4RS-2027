"""Verifiche tecniche - 4 telecamere USB sempre attive, SCATTA salva il fotogramma corrente.

Dipendenze: Python 3.9+  ->  pip install pillow opencv-python customtkinter

Per scoprire quale indice e' quale camera:  python verifiche_tecniche.py --prova-camere
"""
import json
import logging
import re
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
import customtkinter as ctk

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageTk

# ---------- Costanti ----------
BG = "#00A0AB"
GREY = "#eeeeee"
BLACK = "#333333"
ORANGE = "#F29100"
BORDER_RADIUS=26
N_CAM = 4
THUMB_DEFAULT = (320, 180)  # dimensione iniziale 16:9, poi si adatta allo schermo
RADIUS_CAM = 16             # raggio arrotondamento anteprime telecamere
INTERVALLO_MS = 40          # ~25 aggiornamenti al secondo delle anteprime
TIPI_GARA = ["Libere", "Qualifiche", "Sprint", "Gara"]

# ---------- Costanti camere ----------
CAMERA_INDICI = [1, 2, 3, 4]
RISOLUZIONE = (1920, 1080)     # (larghezza, altezza) richiesta a ogni camera
USA_MJPG = True                # la camera comprime lei in MJPG: serve per stare nella banda USB
QUALITA_JPEG = 95              # qualita' del JPEG scritto su disco (0-100)
FALLITI_MAX = 30               # letture consecutive fallite dopo cui la camera e' considerata persa
RIPROVA_S = 2.0                # attesa tra un tentativo di (ri)apertura e il successivo
FRESCO_S = 2.0                 # un fotogramma piu' vecchio di cosi' non viene considerato valido

# Backend: DirectShow su Windows (apre in fretta e rispetta FOURCC/risoluzione), V4L2 su Linux.
if sys.platform.startswith("win"):
    BACKEND = cv2.CAP_DSHOW
elif sys.platform.startswith("linux"):
    BACKEND = cv2.CAP_V4L2
else:
    BACKEND = cv2.CAP_ANY

log = logging.getLogger("camere")

BASE_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
OUT_DIR = BASE_DIR / "scatti"
ELENCHI_FILE = BASE_DIR / "elenchi.json"


def carica_elenchi() -> dict:
    """Legge gli elenchi salvati (tipo, squadra, suffisso). Se mancano usa i valori di default."""
    elenchi = {"tipo": list(TIPI_GARA), "squadra": [], "suffisso": []}
    try:
        dati = json.loads(ELENCHI_FILE.read_text(encoding="utf-8"))
        for chiave in elenchi:
            valori = dati.get(chiave, [])
            if isinstance(valori, list):
                for v in valori:
                    if isinstance(v, str) and v.strip() and v not in elenchi[chiave]:
                        elenchi[chiave].append(v)
    except (OSError, ValueError):
        pass
    return elenchi


def salva_elenchi(elenchi: dict):
    try:
        ELENCHI_FILE.write_text(json.dumps(elenchi, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as e:
        log.warning("Impossibile salvare gli elenchi: %s", e)


def arrotonda_immagine(img: Image.Image, raggio: int, bg_hex: str) -> Image.Image:
    """Arrotonda gli angoli di un'immagine PIL fondendola con lo sfondo della finestra."""
    maschera = Image.new("L", img.size, 0)
    draw = ImageDraw.Draw(maschera)
    draw.rounded_rectangle((0, 0, img.width, img.height), radius=raggio, fill=255)
    sfondo = Image.new("RGB", img.size, bg_hex)
    sfondo.paste(img, (0, 0), maschera)
    return sfondo


def pulisci(testo: str) -> str:
    """Rende una stringa sicura da usare come nome di file/cartella."""
    testo = testo.strip()
    testo = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", testo)  # caratteri vietati dai filesystem
    testo = re.sub(r"\s+", "_", testo)                    # spazi -> underscore
    return testo.strip(".")                               # niente punti iniziali/finali


def prossimo_numero(cartella: Path, base: str) -> int:
    """Guarda i file gia presenti e restituisce il numero di scatto successivo."""
    rx = re.compile(rf"^{re.escape(base)}_(\d+)_cam\d+\.(?:png|jpg)$", re.IGNORECASE)
    massimo = 0
    if cartella.exists():
        for f in cartella.iterdir():
            m = rx.match(f.name)
            if m:
                massimo = max(massimo, int(m.group(1)))
    return massimo + 1


def codifica_jpeg(frame: np.ndarray) -> bytes:
    """Fotogramma BGR -> byte di un JPEG (qualita' QUALITA_JPEG)."""
    ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), QUALITA_JPEG])
    if not ok:
        raise RuntimeError("codifica JPEG fallita")
    return buf.tobytes()


class CameraUSB:
    """Camera USB reale. Un thread dedicato legge di continuo e tiene l'ultimo fotogramma."""
    _apertura_lock = threading.Lock()   # una sola camera alla volta negozia formato e risoluzione

    def __init__(self, numero: int, indice: int):
        self.numero = numero            # 1..N_CAM, e' quello che finisce nel nome file (camN)
        self.indice = indice            # indice OpenCV del dispositivo
        self.messaggio = "connessione..."
        self.risoluzione = None         # (larghezza, altezza) dei fotogrammi che arrivano davvero
        self._lock = threading.Lock()
        self._frame = None
        self._t_frame = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._ciclo, name=f"cam{numero}", daemon=True)
        self._thread.start()

    # ---------- thread di acquisizione ----------
    def _apri(self):
        """Apre la camera e chiede formato e risoluzione. Restituisce il VideoCapture o None."""
        with CameraUSB._apertura_lock:
            cap = cv2.VideoCapture(self.indice, BACKEND)
            if not cap.isOpened():
                cap.release()
                return None
            if USA_MJPG:
                cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, RISOLUZIONE[0])
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, RISOLUZIONE[1])
            return cap

    def _ciclo(self):
        while not self._stop.is_set():
            self.messaggio = "connessione..."
            cap = self._apri()
            if cap is None:
                self.messaggio = "non rilevata"
                log.warning("CAM%d (indice %d): impossibile aprire il dispositivo", self.numero, self.indice)
                self._stop.wait(RIPROVA_S)
                continue
            log.info("CAM%d (indice %d): aperta", self.numero, self.indice)
            falliti = 0
            try:
                while not self._stop.is_set():
                    ok, frame = cap.read()
                    if ok and frame is not None:
                        falliti = 0
                        dim = (frame.shape[1], frame.shape[0])
                        if dim != self.risoluzione:
                            self.risoluzione = dim
                            if dim != RISOLUZIONE:
                                log.warning("CAM%d: risoluzione %dx%d invece di %dx%d",
                                            self.numero, *dim, *RISOLUZIONE)
                        with self._lock:
                            self._frame = frame
                            self._t_frame = time.monotonic()
                    else:
                        falliti += 1
                        if falliti >= FALLITI_MAX:
                            self.messaggio = "segnale perso"
                            log.warning("CAM%d: %d letture fallite di fila, riapro", self.numero, falliti)
                            break
                        time.sleep(0.01)
            finally:
                cap.release()
                with self._lock:
                    self._frame = None
            self._stop.wait(RIPROVA_S)

    # ---------- uso dalla GUI ----------
    def frame_bgr(self):
        """Ultimo fotogramma a piena risoluzione (array BGR di OpenCV) oppure None."""
        with self._lock:
            if self._frame is None or time.monotonic() - self._t_frame > FRESCO_S:
                return None
            return self._frame

    def miniatura(self, dim) -> Image.Image:
        """Anteprima per la GUI con angoli arrotondati (senza scritte)."""
        frame = self.frame_bgr()
        if frame is None:
            img = np.zeros((dim[1], dim[0], 3), np.uint8)  # nero pieno (#000000)
        else:
            img = cv2.resize(frame, dim, interpolation=cv2.INTER_AREA)

        pil_img = Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))
        return arrotonda_immagine(pil_img, RADIUS_CAM, BG)

    def segnala_stop(self):
        self._stop.set()

    def attendi_stop(self):
        self._thread.join(timeout=3)


def prova_camere(massimo: int = 8):
    """Apre ogni indice da 0 a massimo-1, salva una foto di prova e stampa cosa ha trovato."""
    for idx in range(massimo):
        cap = cv2.VideoCapture(idx, BACKEND)
        if not cap.isOpened():
            cap.release()
            continue
        if USA_MJPG:
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, RISOLUZIONE[0])
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, RISOLUZIONE[1])
        ok, frame = False, None
        for _ in range(10):
            ok, frame = cap.read()
        cap.release()
        if ok and frame is not None:
            file = BASE_DIR / f"prova_camera_{idx}.jpg"
            file.write_bytes(codifica_jpeg(frame))
            print(f"indice {idx}: {frame.shape[1]}x{frame.shape[0]} -> {file.name}")
        else:
            print(f"indice {idx}: si apre ma non consegna immagini")


class App(ctk.CTk):
    def __init__(self):
        super().__init__(fg_color=BG)
        ctk.set_appearance_mode("light")
        self.title("Verifiche tecniche")
        self.geometry("1280x720")
        self.minsize(960, 620)

        # Avvia la finestra massimizzata a schermo intero
        self.after(0, self._massimizza)

        self.tipo = tk.StringVar()
        self.squadra = tk.StringVar()
        self.suffisso = tk.StringVar()
        self.nome_file = tk.StringVar()
        self.stato = tk.StringVar()

        self.elenchi = carica_elenchi()
        self.combo = {}
        self.variabili = {"tipo": self.tipo, "squadra": self.squadra, "suffisso": self.suffisso}

        self.thumb_dim = THUMB_DEFAULT

        self.squadra.trace_add("write", self.aggiorna_nome)
        self.suffisso.trace_add("write", self.aggiorna_nome)

        if len(CAMERA_INDICI) != N_CAM or len(set(CAMERA_INDICI)) != N_CAM:
            raise ValueError(f"CAMERA_INDICI deve contenere {N_CAM} indici diversi, non {CAMERA_INDICI}")
        self.cams = [CameraUSB(i + 1, idx) for i, idx in enumerate(CAMERA_INDICI)]
        self.foto = [None] * N_CAM

        self.protocol("WM_DELETE_WINDOW", self.chiudi)
        self.costruisci_ui()
        self.bind("<Configure>", self.aggiorna_dimensioni)
        self.aggiorna_anteprime()

    def _massimizza(self):
        if sys.platform.startswith("win"):
            self.state("zoomed")
        else:
            try:
                self.attributes("-zoomed", True)
            except tk.TclError:
                self.geometry(f"{self.winfo_screenwidth()}x{self.winfo_screenheight()}+0+0")

    # ---------- Interfaccia ----------
    def costruisci_ui(self):
        font_titolo = ("Segoe UI", 45, "bold")
        font_lbl = ("Segoe UI", 24, "bold")
        font_in = ("Segoe UI", 19)
        font_nome = ("Segoe UI", 21, "bold")
        font_btn = ("Segoe UI", 24, "bold")
        font_stato = ("Segoe UI", 17)

        self.columnconfigure(0, weight=1)

        # Distribuzione verticale equilibrata
        self.rowconfigure(0, weight=1)
        self.rowconfigure(3, weight=3)  # riga delle camere prende più spazio verticale
        self.rowconfigure(4, weight=1)
        self.rowconfigure(5, weight=1)

        ctk.CTkLabel(
            self,
            text="VERIFICHE TECNICHE",
            fg_color="transparent",
            text_color="white",
            font=font_titolo
        ).grid(row=0, column=0, pady=(24, 12))

        # Contenitore centrato per limitare la distanza massima tra i 3 input
        box_input = tk.Frame(self, bg=BG)
        box_input.grid(row=1, column=0)

        for col, testo in enumerate(("Tipo di gara", "Squadra", "Suffisso")):
            ctk.CTkLabel(
                box_input,
                text=testo,
                fg_color="transparent",
                text_color="white",
                font=font_lbl
            ).grid(row=0, column=col, padx=18, pady=(6, 4))

        # Tipo, Squadra, Suffisso: ComboBox editabili; i valori nuovi vengono memorizzati
        for col, chiave in enumerate(("tipo", "squadra", "suffisso")):
            combo = ctk.CTkComboBox(
                box_input,
                variable=self.variabili[chiave],
                values=self.elenchi[chiave] or [""],
                state="normal",
                fg_color=GREY,
                text_color="black",
                button_color="#dcdcdc",
                button_hover_color="#cccccc",
                dropdown_fg_color=GREY,
                dropdown_text_color="black",
                dropdown_font=font_in,
                corner_radius=BORDER_RADIUS,
                border_width=0,
                font=font_in,
                justify="center",
                width=300,
                height=52
            )
            combo.grid(row=1, column=col, padx=18, pady=(4, 0))
            self.combo[chiave] = combo

        # Rettangolo lungo arrotondato: nome file risultante (largo quanto i 3 input)
        ctk.CTkLabel(
            self,
            textvariable=self.nome_file,
            fg_color=GREY,
            text_color="black",
            corner_radius=BORDER_RADIUS,
            font=font_nome,
            width=500,
            height=52
        ).grid(row=2, column=0, pady=(26, 20))

        # I 4 riquadri con il flusso delle camere (si ridimensionano con la finestra)
        riga = tk.Frame(self, bg=BG)
        riga.grid(row=3, column=0, sticky="ew", padx=24)
        for i in range(N_CAM):
            riga.columnconfigure(i, weight=1)

        img_vuota = arrotonda_immagine(Image.new("RGB", self.thumb_dim, BLACK), RADIUS_CAM, BG)
        vuota = ImageTk.PhotoImage(img_vuota)
        self.vuota = vuota
        self.riquadri = []
        for i in range(N_CAM):
            lbl = tk.Label(riga, image=vuota, bg=BG, bd=0)
            lbl.grid(row=0, column=i, padx=12)
            self.riquadri.append(lbl)

        # Bottone SCATTA arrotondato e più grande
        ctk.CTkButton(
            self,
            text="SCATTA",
            command=self.scatta,
            fg_color=ORANGE,
            hover_color="#d98100",
            text_color="white",
            corner_radius=24,
            font=font_btn,
            width=280,
            height=64,
            cursor="hand2"
        ).grid(row=4, column=0, pady=(24, 0))

        # Stato in basso
        ctk.CTkLabel(
            self,
            textvariable=self.stato,
            fg_color="transparent",
            text_color="white",
            font=font_stato,
            wraplength=1300
        ).grid(row=5, column=0, pady=(12, 24))

    # ---------- Ridimensionamento dinamico ----------
    def aggiorna_dimensioni(self, event):
        """Ricalcola la dimensione 16:9 delle 4 anteprime in base alla larghezza/altezza finestra."""
        if event.widget is not self:
            return
        w_finestra = event.width
        h_finestra = event.height

        # Calcola la larghezza massima per ogni camera lasciando margini comodi
        spazio_orizzontale = w_finestra - 140
        cam_w = max(180, int(spazio_orizzontale / N_CAM))
        cam_h = int(cam_w * 9 / 16)

        # Limita l'altezza massima al 44% dello schermo per lasciare respiro alle scritte più grandi
        max_h = max(120, int(h_finestra * 0.44))
        if cam_h > max_h:
            cam_h = max_h
            cam_w = int(cam_h * 16 / 9)

        self.thumb_dim = (cam_w, cam_h)

    # ---------- Logica ----------
    def aggiorna_nome(self, *_):
        squadra = pulisci(self.squadra.get())
        suffisso = pulisci(self.suffisso.get())
        self.nome_file.set(f"{squadra}_{suffisso}" if squadra or suffisso else "")

    def aggiungi_voce(self, chiave: str):
        """Se il testo scritto non e' ancora nell'elenco lo aggiunge e lo rende selezionabile dalla lista."""
        valore = self.variabili[chiave].get().strip()
        if not valore:
            return
        lista = self.elenchi[chiave]
        if any(valore.casefold() == v.casefold() for v in lista):
            return
        lista.append(valore)
        lista.sort(key=str.casefold)
        self.combo[chiave].configure(values=lista)
        salva_elenchi(self.elenchi)

    def aggiorna_anteprime(self):
        """Mostra l'ultima anteprima di ogni camera e poi si riprogramma da sola."""
        for i, cam in enumerate(self.cams):
            self.foto[i] = ImageTk.PhotoImage(cam.miniatura(self.thumb_dim))
            self.riquadri[i].configure(image=self.foto[i])
        self.after(INTERVALLO_MS, self.aggiorna_anteprime)

    def scatta(self):
        squadra = pulisci(self.squadra.get())
        suffisso = pulisci(self.suffisso.get())
        tipo = pulisci(self.tipo.get()) or "senza_tipo"

        if not squadra or not suffisso:
            self.stato.set("Inserisci sia la squadra sia il suffisso.")
            return

        frames = [cam.frame_bgr() for cam in self.cams]
        mancanti = [str(i + 1) for i, f in enumerate(frames) if f is None]
        if len(mancanti) == N_CAM:
            self.stato.set("Scatto annullato: nessuna camera sta consegnando immagini.")
            return

        base = f"{squadra}_{suffisso}"
        cartella = OUT_DIR / tipo
        try:
            cartella.mkdir(parents=True, exist_ok=True)
            n = prossimo_numero(cartella, base)
            jpegs = {i: codifica_jpeg(f) for i, f in enumerate(frames) if f is not None}
            for i, dati in jpegs.items():
                (cartella / f"{base}_{n:02d}_cam{i + 1}.jpg").write_bytes(dati)
        except (OSError, RuntimeError, cv2.error) as e:
            self.stato.set(f"Errore di salvataggio: {e}")
            return

        msg = f"Scatto {n:02d} salvato in {cartella}"
        if mancanti:
            msg += f" - ATTENZIONE: serie incompleta, mancano le camere {', '.join(mancanti)}."
        self.stato.set(msg)

        # Scatto riuscito: memorizzo i valori nuovi negli elenchi e svuoto i campi
        for chiave in ("tipo", "squadra", "suffisso"):
            self.aggiungi_voce(chiave)
            self.variabili[chiave].set("")

    def chiudi(self):
        """Ferma i thread e rilascia le camere prima di chiudere."""
        for cam in self.cams:
            cam.segnala_stop()
        for cam in self.cams:
            cam.attendi_stop()
        self.destroy()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if "--prova-camere" in sys.argv:
        prova_camere()
    else:
        App().mainloop()