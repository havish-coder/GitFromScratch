import random


def train_test_split(items, test_size, random_state):
    items = list(items)
    random.Random(random_state).shuffle(items)
    cut = round(len(items) * test_size)
    return items[cut:], items[:cut]
