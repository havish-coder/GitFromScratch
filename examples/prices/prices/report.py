"""Print a short report: python -m prices.report"""

from prices.clean import load
from prices.model import predict, score, split, train

EXAMPLE = {"area": 90, "rooms": 3, "age": 20, "distance": 5}


def main():
    houses, dropped = load()
    learn, test = split(houses)
    model = train(learn)
    print(f"rows kept: {len(houses)}, dropped: {sum(dropped.values())}")
    for reason, count in sorted(dropped.items()):
        print(f"  {reason}: {count}")
    print(f"score on {len(test)} unseen houses (R squared): {score(model, test):.3f}")
    print(f"price of a 90 square metre house: {predict(model, EXAMPLE):,.0f}")


if __name__ == "__main__":
    main()
