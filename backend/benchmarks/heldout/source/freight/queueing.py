class Queue:
    def __init__(self):
        self.pending = []

    def submit(self, handler, *args):
        self.pending.append((handler, args))

    def drain(self):
        while self.pending:
            handler, args = self.pending.pop(0)
            handler(*args)
