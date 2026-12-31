"""Linear regression by the normal equations, in plain Python."""


class LinearRegression:
    def fit(self, rows, targets):
        rows = [[1.0, *row] for row in rows]
        size = len(rows[0])
        # (X^T X | X^T y), solved by Gauss-Jordan elimination.
        table = [[sum(row[i] * row[j] for row in rows) for j in range(size)]
                 + [sum(row[i] * y for row, y in zip(rows, targets, strict=True))]
                 for i in range(size)]
        for i in range(size):
            pivot = max(range(i, size), key=lambda k: abs(table[k][i]))
            table[i], table[pivot] = table[pivot], table[i]
            table[i] = [value / table[i][i] for value in table[i]]
            for k in range(size):
                if k != i:
                    table[k] = [a - table[k][i] * b for a, b in zip(table[k], table[i])]
        self.weights = [line[-1] for line in table]
        return self

    def predict(self, rows):
        return [sum(w * x for w, x in zip(self.weights, [1.0, *row], strict=True)) for row in rows]

    def score(self, rows, targets):
        mean = sum(targets) / len(targets)
        wrong = sum((y - guess) ** 2 for y, guess in zip(targets, self.predict(rows)))
        return 1 - wrong / sum((y - mean) ** 2 for y in targets)
