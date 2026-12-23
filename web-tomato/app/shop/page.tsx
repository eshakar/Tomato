import type { Metadata } from "next";

import { Shop } from "./shop";

export const metadata: Metadata = {
  title: "Help with an order",
  description: "Ask about an order and get a refund where the shop's rules allow one.",
};

export default function ShopPage() {
  return <Shop />;
}
