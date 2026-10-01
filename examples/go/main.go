package main

import "fmt"

type Order struct {
	Customer   string
	ItemPrices []int
}

func totalPrice(order Order) int {
	total := 0
	for index := 0; index < len(order.ItemPrices); index++ {
		total += order.ItemPrices[index]
	}
	return total
}

func main() {
	orders := map[string]Order{
		"alice": {"alice", []int{10, 20, 30}},
		"bob":   {"bob", []int{5, 5}},
	}
	for name, order := range orders {
		fmt.Printf("total for %s: %d\n", name, totalPrice(order))
	}
}
