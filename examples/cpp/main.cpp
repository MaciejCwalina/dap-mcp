#include <iostream>
#include <map>
#include <string>
#include <vector>

struct Order {
    std::string customer;
    std::vector<int> item_prices;
};

int total_price(const Order& order) {
    int total = 0;
    for (size_t index = 0; index <= order.item_prices.size(); ++index) {
        total += order.item_prices[index];
    }
    return total;
}

int main() {
    std::map<std::string, Order> orders;
    orders["alice"] = {"alice", {10, 20, 30}};
    orders["bob"] = {"bob", {5, 5}};
    std::string name;
    std::cout << "name? " << std::flush;
    std::cin >> name;
    std::cout << "total for " << name << ": " << total_price(orders[name]) << std::endl;
    return 0;
}
