import type { Order } from "../../api/schema";

// OrderDetail renders one order response from the API.
export function OrderDetail({ order }: { order: Order }) {
  return (
    <section>
      <h2>Order {order.id}</h2>
      <p>Status: {order.status}</p>
      <p>Total: {(order.total_cents / 100).toFixed(2)}</p>
    </section>
  );
}
