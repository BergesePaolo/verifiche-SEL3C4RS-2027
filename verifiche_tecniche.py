"""Verifiche tecniche - 4 telecamere (simulate) sempre attive, SCATTA salva il fotogramma corrente.

Dipendenze: Python 3.9+, Pillow >= 10.1  ->  pip install pillow
"""
import re
import sys
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import ttk

from PIL import Image, ImageDraw, ImageFont, ImageTk

# ---------- Costanti ----------
BG = "#00A0AB"
GREY = "#D9D9D9"
ORANGE = "#F29100"
N_CAM = 4
THUMB = (175, 115)       # dimensione delle anteprime a schermo
INTERVALLO_MS = 40       # ~25 fotogrammi al secondo
TIPI_GARA = ["Libere", "Qualifiche", "Sprint", "Gara"]
COLORI_SIM = ["#E76F51", "#2A9D8F", "#E9C46A", "#6A4C93"]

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
    rx = re.compile(rf"^{re.escape(base)}_(\d+)_cam\d+\.png$", re.IGNORECASE)
    massimo = 0
    if cartella.exists():
        for f in cartella.iterdir():
            m = rx.match(f.name)
            if m:
                massimo = max(massimo, int(m.group(1)))
    return massimo + 1


class CameraSimulata:
    """Telecamera finta. Una camera vera deve solo offrire lo stesso metodo get_frame()."""
    W, H = 640, 420

    def __init__(self, indice: int):
        self.indice = indice
        self.t0 = time.monotonic()
        self.f_grande = ImageFont.load_default(size=56)
        self.f_piccolo = ImageFont.load_default(size=28)

    def get_frame(self) -> Image.Image:
        img = Image.new("RGB", (self.W, self.H), COLORI_SIM[self.indice % len(COLORI_SIM)])
        d = ImageDraw.Draw(img, "RGBA")
        # barra che scorre: se si muove, il "video" e' vivo
        x = int((time.monotonic() - self.t0) * 250 + self.indice * 120) % (self.W + 120) - 120
        d.rectangle([x, 0, x + 120, self.H], fill=(255, 255, 255, 64))
        d.text((self.W / 2, self.H / 2 - 30), f"CAM {self.indice + 1}", font=self.f_grande, fill="white", anchor="mm")
        d.text((self.W / 2, self.H / 2 + 40), datetime.now().strftime("%H:%M:%S.%f")[:-3],
               font=self.f_piccolo, fill="white", anchor="mm")
        return img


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

        self.cams = [CameraSimulata(i) for i in range(N_CAM)]
        self.ultimi = [None] * N_CAM   # ultimo fotogramma a piena risoluzione di ogni camera
        self.foto = [None] * N_CAM     # riferimenti alle PhotoImage (altrimenti spariscono)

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
        """Legge un fotogramma da ogni camera e poi si riprogramma da sola (niente while True)."""
        for i, cam in enumerate(self.cams):
            frame = cam.get_frame()
            self.ultimi[i] = frame
            self.foto[i] = ImageTk.PhotoImage(frame.resize(THUMB))
            self.riquadri[i].configure(image=self.foto[i])
        self.after(INTERVALLO_MS, self.aggiorna_anteprime)

    def scatta(self):
        squadra = pulisci(self.squadra.get())
        suffisso = pulisci(self.suffisso.get())
        tipo = pulisci(self.tipo.get()) or "senza_tipo"

        if not squadra or not suffisso:
            self.stato.set("Inserisci sia la squadra sia il suffisso.")
            return
        if any(f is None for f in self.ultimi):
            return  # le camere non hanno ancora prodotto un fotogramma

        base = f"{squadra}_{suffisso}"
        cartella = OUT_DIR / tipo
        try:
            cartella.mkdir(parents=True, exist_ok=True)
            n = prossimo_numero(cartella, base)
            # si salvano i fotogrammi gia in memoria: non si rilegge la camera nel click
            for i, frame in enumerate(self.ultimi):
                frame.save(cartella / f"{base}_{n:02d}_cam{i + 1}.png")
        except OSError as e:
            self.stato.set(f"Errore di salvataggio: {e}")
            return

        self.stato.set(f"Scatto {n:02d} salvato in {cartella}")


if __name__ == "__main__":
    App().mainloop()
