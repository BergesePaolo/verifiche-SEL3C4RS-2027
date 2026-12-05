"""Verifiche tecniche - 4 telecamere USB sempre attive, SCATTA salva il fotogramma corrente.

Dipendenze: Python 3.9+  ->  pip install pillow opencv-python

Per scoprire quale indice e' quale camera:  python verifiche_tecniche.py --prova-camere
"""
import logging
import re
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk

import cv2
import numpy as np
from PIL import Image, ImageTk

# ---------- Costanti ----------
BG = "#00A0AB"
GREY = "#D9D9D9"
ORANGE = "#F29100"
N_CAM = 4
THUMB = (175, 98)        # anteprime a schermo, in 16:9 come i fotogrammi 1920x1080
INTERVALLO_MS = 40       # ~25 aggiornamenti al secondo delle anteprime
TIPI_GARA = ["Libere", "Qualifiche", "Sprint", "Gara"]

# ---------- Costanti camere ----------
# Indice OpenCV di CAM1..CAM4. L'indice 0 e' di norma la webcam integrata del PC: lo si salta, cosi'
# quella camera non viene mai aperta. Non e' garantito: verifica con  --prova-camere  (vedi sotto).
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

# Se gira come .exe (PyInstaller) la base e' la cartella dell'exe, altrimenti quella dello script.
# __file__ nell'exe --onefile punta a una cartella temporanea che sparisce alla chiusura.
BASE_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
OUT_DIR = BASE_DIR / "scatti"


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
    """Fotogramma BGR -> byte di un JPEG (qualita' QUALITA_JPEG).

    Si usa imencode + scrittura con Path invece di cv2.imwrite: imwrite sotto Windows non gestisce
    i percorsi con caratteri non ASCII (accenti nel nome squadra o nella cartella) e in quel caso
    restituisce False senza alcuna eccezione, cioe' il file semplicemente non viene salvato.
    """
    ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), QUALITA_JPEG])
    if not ok:
        raise RuntimeError("codifica JPEG fallita")
    return buf.tobytes()


class CameraUSB:
    """Camera USB reale. Un thread dedicato legge di continuo e tiene l'ultimo fotogramma.

    Perche' un thread per camera:
    - cap.read() blocca finche' la camera non consegna un fotogramma: 4 read() in fila nel thread
      di Tkinter congelerebbero la finestra;
    - il driver accoda i fotogrammi: leggendo solo al click si otterrebbe un fotogramma vecchio.
      Leggendo sempre, quello in memoria e' al massimo di 1/fps secondi fa.
    Il thread non tocca mai Tkinter (Tk non e' thread-safe): la GUI chiede solo i dati.
    """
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
            # L'ordine conta: prima il formato (MJPG), poi la risoluzione. Se si imposta prima la
            # risoluzione la camera puo' restare su YUV non compresso, che a 1080p non passa
            # nemmeno su un bus USB dedicato a ~30 fps.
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
                    ok, frame = cap.read()      # ogni read() restituisce un array nuovo: non si sovrascrive
                    if ok and frame is not None:
                        falliti = 0
                        dim = (frame.shape[1], frame.shape[0])
                        if dim != self.risoluzione:   # si fida del fotogramma, non di cap.get()
                            self.risoluzione = dim
                            if dim != RISOLUZIONE:
                                log.warning("CAM%d: risoluzione %dx%d invece di %dx%d",
                                            self.numero, *dim, *RISOLUZIONE)
                        with self._lock:
                            self._frame = frame
                            self._t_frame = time.monotonic()
                    else:
                        # un singolo fallimento e' un fotogramma perso: si riprova subito;
                        # solo una serie consecutiva indica che la camera e' sparita
                        falliti += 1
                        if falliti >= FALLITI_MAX:
                            self.messaggio = "segnale perso"
                            log.warning("CAM%d: %d letture fallite di fila, riapro", self.numero, falliti)
                            break
                        time.sleep(0.01)
            finally:
                cap.release()                   # lo rilascia sempre il thread che l'ha aperta
                with self._lock:
                    self._frame = None          # niente fotogrammi vecchi spacciati per attuali
            self._stop.wait(RIPROVA_S)

    # ---------- uso dalla GUI ----------
    def frame_bgr(self):
        """Ultimo fotogramma a piena risoluzione (array BGR di OpenCV) oppure None se la camera
        non sta consegnando. L'array e' condiviso con il thread: leggerlo si', modificarlo no."""
        with self._lock:
            if self._frame is None or time.monotonic() - self._t_frame > FRESCO_S:
                return None
            return self._frame

    def miniatura(self, dim) -> Image.Image:
        """Anteprima per la GUI, con numero camera e risoluzione (solo a schermo, non nei file)."""
        frame = self.frame_bgr()
        if frame is None:
            img = np.full((dim[1], dim[0], 3), 70, np.uint8)
            self._testo(img, f"CAM {self.numero}", 40, (255, 255, 255))
            self._testo(img, self.messaggio, 62, (0, 145, 242))
        else:
            img = cv2.resize(frame, dim, interpolation=cv2.INTER_AREA)
            giusta = self.risoluzione == RISOLUZIONE
            self._testo(img, f"CAM {self.numero}  {self.risoluzione[0]}x{self.risoluzione[1]}", 12,
                        (255, 255, 255) if giusta else (0, 145, 242))
        return Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))

    @staticmethod
    def _testo(img, testo, y, colore):
        cv2.putText(img, testo, (6, y), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (0, 0, 0), 2, cv2.LINE_AA)
        cv2.putText(img, testo, (6, y), cv2.FONT_HERSHEY_SIMPLEX, 0.4, colore, 1, cv2.LINE_AA)

    def segnala_stop(self):
        self._stop.set()

    def attendi_stop(self):
        self._thread.join(timeout=3)


def prova_camere(massimo: int = 8):
    """Apre ogni indice da 0 a massimo-1, salva una foto di prova e stampa cosa ha trovato.

    OpenCV non sa dire se una camera e' interna o esterna: l'unico modo sicuro e' guardare la foto
    prova_camera_N.jpg (la webcam del PC inquadra te, le altre inquadrano le auto) e mettere in
    CAMERA_INDICI gli indici di quelle esterne, nell'ordine CAM1..CAM4.
    """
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
        for _ in range(10):   # le prime letture sono spesso nere: la camera sta regolando l'esposizione
            ok, frame = cap.read()
        cap.release()
        if ok and frame is not None:
            file = BASE_DIR / f"prova_camera_{idx}.jpg"
            file.write_bytes(codifica_jpeg(frame))
            print(f"indice {idx}: {frame.shape[1]}x{frame.shape[0]} -> {file.name}")
        else:
            print(f"indice {idx}: si apre ma non consegna immagini")


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Verifiche tecniche")
        self.configure(bg=BG)
        self.geometry("790x450")
        self.resizable(False, False)

        self.tipo = tk.StringVar()
        self.squadra = tk.StringVar()
        self.suffisso = tk.StringVar()
        self.nome_file = tk.StringVar()
        self.stato = tk.StringVar()

        # ogni volta che squadra o suffisso cambiano, ricalcola il nome file
        self.squadra.trace_add("write", self.aggiorna_nome)
        self.suffisso.trace_add("write", self.aggiorna_nome)

        if len(CAMERA_INDICI) != N_CAM or len(set(CAMERA_INDICI)) != N_CAM:
            raise ValueError(f"CAMERA_INDICI deve contenere {N_CAM} indici diversi, non {CAMERA_INDICI}")
        # le camere si aprono nei loro thread: la finestra compare subito, senza aspettare l'hardware
        self.cams = [CameraUSB(i + 1, idx) for i, idx in enumerate(CAMERA_INDICI)]
        self.foto = [None] * N_CAM     # riferimenti alle PhotoImage (altrimenti spariscono)

        self.protocol("WM_DELETE_WINDOW", self.chiudi)
        self.costruisci_ui()
        self.aggiorna_anteprime()      # avvia il ciclo video

    # ---------- Interfaccia ----------
    def costruisci_ui(self):
        font_lbl = ("Segoe UI", 12)
        font_in = ("Segoe UI", 11)

        tk.Label(self, text="VERIFICHE TECNICHE", bg=BG, fg="white",
                 font=("Segoe UI", 12)).grid(row=0, column=0, columnspan=3, pady=(18, 14))
        for col in range(3):
            self.columnconfigure(col, weight=1)
        for col, testo in enumerate(("Tipo di gara", "Squadra", "Suffisso")):
            tk.Label(self, text=testo, bg=BG, fg="white", font=font_lbl).grid(row=1, column=col)

        # Tipo di gara: combobox EDITABILE (state="normal": scegli dalla tendina o scrivi)
        stile = ttk.Style(self)
        stile.theme_use("clam")  # il tema di default ignora i colori personalizzati
        stile.configure("TCombobox", fieldbackground=GREY, background=GREY,
                        foreground="black", arrowcolor="#444", borderwidth=0)
        ttk.Combobox(self, textvariable=self.tipo, values=TIPI_GARA, state="normal",
                     font=font_in, justify="center", width=20
                     ).grid(row=2, column=0, pady=(4, 0), ipady=3)

        for col, var in ((1, self.squadra), (2, self.suffisso)):
            tk.Entry(self, textvariable=var, bg=GREY, relief="flat", font=font_in,
                     justify="center", width=22
                     ).grid(row=2, column=col, pady=(4, 0), ipady=5)

        # Rettangolo lungo: nome file risultante (una Label: sola lettura)
        tk.Label(self, textvariable=self.nome_file, bg=GREY, font=font_in,
                 width=42, pady=4).grid(row=3, column=0, columnspan=3, pady=(18, 18))

        # I 4 riquadri con il flusso delle camere
        riga = tk.Frame(self, bg=BG)
        riga.grid(row=4, column=0, columnspan=3)
        vuota = ImageTk.PhotoImage(Image.new("RGB", THUMB, GREY))
        self.vuota = vuota
        self.riquadri = []
        for i in range(N_CAM):
            lbl = tk.Label(riga, image=vuota, bg=GREY, bd=0)
            lbl.grid(row=0, column=i, padx=10)
            self.riquadri.append(lbl)

        tk.Button(self, text="SCATTA", command=self.scatta, bg=ORANGE, fg="white",
                  activebackground="#d98100", activeforeground="white", relief="flat",
                  font=("Segoe UI", 13), padx=20, pady=2, cursor="hand2"
                  ).grid(row=5, column=0, columnspan=3, pady=(22, 0))

        tk.Label(self, textvariable=self.stato, bg=BG, fg="white", font=("Segoe UI", 10),
                 wraplength=740).grid(row=6, column=0, columnspan=3, pady=(12, 0))

    # ---------- Logica ----------
    def aggiorna_nome(self, *_):
        squadra = pulisci(self.squadra.get())
        suffisso = pulisci(self.suffisso.get())
        self.nome_file.set(f"{squadra}_{suffisso}" if squadra or suffisso else "")

    def aggiorna_anteprime(self):
        """Mostra l'ultima anteprima di ogni camera e poi si riprogramma da sola (niente while True)."""
        for i, cam in enumerate(self.cams):
            self.foto[i] = ImageTk.PhotoImage(cam.miniatura(THUMB))
            self.riquadri[i].configure(image=self.foto[i])
        self.after(INTERVALLO_MS, self.aggiorna_anteprime)

    def scatta(self):
        squadra = pulisci(self.squadra.get())
        suffisso = pulisci(self.suffisso.get())
        tipo = pulisci(self.tipo.get()) or "senza_tipo"

        if not squadra or not suffisso:
            self.stato.set("Inserisci sia la squadra sia il suffisso.")
            return

        # Si prendono i fotogrammi uno dopo l'altro, subito: sono gia in memoria (letti dai thread),
        # quindi il click non aspetta le camere e gli scatti sono praticamente simultanei.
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
            # si codificano solo le camere attive; il numero camN resta quello della camera,
            # quindi con la CAM2 spenta si salvano cam1, cam3, cam4 e il buco si vede nei nomi
            jpegs = {i: codifica_jpeg(f) for i, f in enumerate(frames) if f is not None}
            for i, dati in jpegs.items():              # prima si codifica tutto, poi si scrive
                (cartella / f"{base}_{n:02d}_cam{i + 1}.jpg").write_bytes(dati)
        except (OSError, RuntimeError, cv2.error) as e:
            self.stato.set(f"Errore di salvataggio: {e}")
            return

        msg = f"Scatto {n:02d} salvato in {cartella}"
        if mancanti:
            msg += f" - ATTENZIONE: serie incompleta, mancano le camere {', '.join(mancanti)}."
        self.stato.set(msg)

    def chiudi(self):
        """Ferma i thread e rilascia le camere prima di chiudere (altrimenti restano occupate)."""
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