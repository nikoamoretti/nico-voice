"""The window of evals/click_test.py: a 15 x 15 grid with one lit square, and a new one each time it is hit (as in the test in
OpenAI's Skydive evaluation video). Every hit and miss goes to the log given as the first argument. Not run by itself."""
import json, random, sys, time, tkinter as tk
LOG, N, CELL = sys.argv[1], 15, 40
root = tk.Tk(); root.title("voice-os click test"); root.configure(bg="#0b0d12")
root.geometry(f"{N * CELL + 40}x{N * CELL + 90}+440+90"); root.attributes("-topmost", True)
tk.Label(root, text="Click the blue square", font=("Helvetica", 20), fg="white", bg="#0b0d12").pack(pady=(10, 4))
c = tk.Canvas(root, width=N * CELL, height=N * CELL, bg="#141a26", highlightthickness=0); c.pack()
for i in range(N + 1):
    c.create_line(i * CELL, 0, i * CELL, N * CELL, fill="#5a6a85"); c.create_line(0, i * CELL, N * CELL, i * CELL, fill="#5a6a85")
state = {"cell": None, "shown": 0.0, "sq": None}
out = open(LOG, "a", buffering=1)
def log(**kw): out.write(json.dumps({"t": time.time(), **kw}) + "\n")
def show():
    cell = state["cell"]
    while cell == state["cell"]:
        cell = (random.randrange(N), random.randrange(N))
    if state["sq"]: c.delete(state["sq"])
    x, y = cell[0] * CELL, cell[1] * CELL
    state.update(cell=cell, shown=time.time(), sq=c.create_rectangle(x + 2, y + 2, x + CELL - 2, y + CELL - 2, fill="#4a9cf5", outline=""))
    log(kind="shown", cell=cell)
def click(e):
    cell = (e.x // CELL, e.y // CELL)
    if cell == state["cell"]:
        log(kind="hit", cell=cell, reaction=time.time() - state["shown"]); show()
    else:
        log(kind="miss", cell=cell, want=state["cell"])
c.bind("<Button-1>", click)
def ready():
    root.lift(); root.focus_force(); root.update_idletasks()
    log(kind="window", x=c.winfo_rootx(), y=c.winfo_rooty(), w=N * CELL, h=N * CELL)
    show()
root.after(600, ready)
root.after(int(float(sys.argv[2]) * 1000), root.destroy)
root.mainloop()
