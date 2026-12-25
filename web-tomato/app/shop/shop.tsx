"use client";

import { type FormEvent, useCallback, useEffect, useRef, useState } from "react";

import { Glass } from "@/components/glass";
import { Button } from "@/components/ui";
import { ApiError, messageOf, read, type RefundSchemas, shop } from "@/lib/api/client";
import { clock, day, inr } from "@/lib/format";

import styles from "./shop.module.scss";

type Customer = RefundSchemas["CustomerView"];
type Order = RefundSchemas["OrderView"];
type Conversation = RefundSchemas["ConversationView"];
type Proposal = RefundSchemas["ProposalView"];
type Refund = RefundSchemas["RefundView"];

// Which conversation this tab is in. An ID only: the sign-in itself is an HttpOnly cookie.
const OPEN = "tomato:shop:conversation";

/** The customer's side of the refund agent: their orders, the chat, and their own confirmation. */
export function Shop() {
  const [customer, setCustomer] = useState<Customer | null | undefined>(undefined);
  const [problem, setProblem] = useState<string | null>(null);

  useEffect(() => {
    read(shop.GET("/api/refunds/session"))
      .then((found) => setCustomer(found ?? null))
      .catch((cause: unknown) => {
        setProblem(messageOf(cause));
        setCustomer(null);
      });
  }, []);

  const forget = useCallback(() => setCustomer(null), []);

  const signOut = async () => {
    await read(shop.DELETE("/api/refunds/session")).catch(() => undefined);
    sessionStorage.removeItem(OPEN);
    setCustomer(null);
  };

  return (
    <div className={styles.page}>
      <header className={styles.top}>
        <p className={styles.mark}>Tomato Store</p>
        {customer && (
          <p className={styles.who}>
            <span>Signed in as {customer.name}</span>
            <button type="button" className={styles.link} onClick={() => void signOut()}>
              Sign out
            </button>
          </p>
        )}
      </header>
      <p className={styles.demo}>A demo shop. The orders are made up and no money moves.</p>
      {problem && (
        <p className={styles.problem} role="alert">
          {problem}
        </p>
      )}
      {customer === undefined ? (
        <p className={styles.quiet} aria-live="polite">
          Loading
        </p>
      ) : customer ? (
        <Desk customer={customer} signedOut={forget} />
      ) : (
        <SignIn signedIn={setCustomer} />
      )}
    </div>
  );
}

function SignIn({ signedIn }: { signedIn: (customer: Customer) => void }) {
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      signedIn(await read(shop.POST("/api/refunds/session", { body: { token: code.trim() } })));
    } catch (cause) {
      setError(messageOf(cause));
    } finally {
      setCode("");
      setBusy(false);
    }
  };

  return (
    <main className={styles.signIn}>
      <h1 className={styles.title}>Help with an order</h1>
      <p>Sign in to see your orders and ask about a refund.</p>
      <form onSubmit={(event) => void submit(event)} className={styles.signInForm}>
        <label htmlFor="code">Sign-in code</label>
        <input
          id="code"
          type="password"
          autoComplete="off"
          spellCheck={false}
          value={code}
          maxLength={100}
          onChange={(event) => setCode(event.target.value)}
          aria-describedby={error ? "code-error" : "code-help"}
        />
        <p id="code-help" className={styles.quiet}>
          In this demo, an administrator makes a customer on the console&apos;s Refunds page and opens this page
          signed in as them.
        </p>
        {error && (
          <p id="code-error" className={styles.problem} role="alert">
            {error}
          </p>
        )}
        <Button type="submit" tone="primary" busy={busy} disabled={!code.trim()}>
          Sign in
        </Button>
      </form>
    </main>
  );
}

function status(order: Order): string {
  if (order.refunded) return "Refunded";
  if (order.status === "delivered") return order.delivered_on ? `Delivered ${day(order.delivered_on)}` : "Delivered";
  if (order.status === "shipped") return "On its way";
  if (order.status === "processing") return "Being prepared";
  return order.status.replaceAll("_", " ");
}

function Desk({ customer, signedOut }: { customer: Customer; signedOut: () => void }) {
  const [orders, setOrders] = useState<Order[] | null>(null);
  const [talk, setTalk] = useState<Conversation | null>(null);
  const [text, setText] = useState("");
  const [waiting, setWaiting] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [paid, setPaid] = useState<{ refund: Refund; item: string } | null>(null);
  const box = useRef<HTMLTextAreaElement>(null);
  const end = useRef<HTMLDivElement>(null);

  /** A 401 means the sign-in ended, so the page goes back to signing in. */
  const guard = useCallback(
    async <T,>(work: () => Promise<T>): Promise<T | undefined> => {
      setError(null);
      try {
        return await work();
      } catch (cause) {
        if (cause instanceof ApiError && cause.status === 401) {
          sessionStorage.removeItem(OPEN);
          signedOut();
          return undefined;
        }
        setError(messageOf(cause));
        return undefined;
      }
    },
    [signedOut],
  );

  const loadOrders = useCallback(
    () => guard(async () => setOrders(await read(shop.GET("/api/refunds/orders")))),
    [guard],
  );

  useEffect(() => {
    read(shop.GET("/api/refunds/orders"))
      .then(setOrders)
      .catch((cause: unknown) => {
        if (cause instanceof ApiError && cause.status === 401) signedOut();
        else setError(messageOf(cause));
      });
    const open = sessionStorage.getItem(OPEN);
    if (open) {
      read(shop.GET("/api/refunds/conversations/{conversation_id}", { params: { path: { conversation_id: open } } }))
        .then(setTalk)
        .catch(() => sessionStorage.removeItem(OPEN));
    }
  }, [signedOut]);

  useEffect(() => {
    end.current?.scrollIntoView?.({ block: "nearest" });
  }, [talk, waiting]);

  const itemOf = (orderId: string) => orders?.find((order) => order.id === orderId)?.item ?? `order ${orderId}`;

  const send = async (event: FormEvent) => {
    event.preventDefault();
    const message = text.trim();
    if (!message || waiting) return;
    setWaiting(message);
    setText("");
    setPaid(null);
    await guard(async () => {
      const open = talk ?? (await read(shop.POST("/api/refunds/conversations")));
      sessionStorage.setItem(OPEN, open.id);
      setTalk(open);
      setTalk(
        await read(
          shop.POST("/api/refunds/conversations/{conversation_id}/messages", {
            params: { path: { conversation_id: open.id } },
            body: { text: message },
          }),
        ),
      );
    });
    setWaiting(null);
  };

  const answer = async (proposal: Proposal, yes: boolean) => {
    if (!talk) return;
    setWaiting(yes ? "confirm" : "decline");
    const path = { conversation_id: talk.id, proposal_id: proposal.id };
    await guard(async () => {
      if (yes) {
        const refund = await read(
          shop.POST("/api/refunds/conversations/{conversation_id}/proposals/{proposal_id}/confirm", {
            params: { path },
            body: { amount_inr: proposal.amount_inr },
          }),
        );
        setPaid({ refund, item: itemOf(proposal.order_id) });
        await loadOrders();
      } else {
        await read(
          shop.POST("/api/refunds/conversations/{conversation_id}/proposals/{proposal_id}/decline", {
            params: { path },
          }),
        );
      }
      setTalk(
        await read(
          shop.GET("/api/refunds/conversations/{conversation_id}", { params: { path: { conversation_id: talk.id } } }),
        ),
      );
    });
    setWaiting(null);
  };

  const ask = (order: Order) => {
    setText(`About my order ${order.id} (${order.item}): `);
    box.current?.focus();
  };

  const startOver = () => {
    sessionStorage.removeItem(OPEN);
    setTalk(null);
    setPaid(null);
    setError(null);
  };

  const proposal = talk?.proposal;
  const thinking = waiting !== null && waiting !== "confirm" && waiting !== "decline";

  return (
    <main>
      <Glass className={styles.desk}>
        <section className={styles.orders} aria-labelledby="orders">
          <h1 id="orders" className={styles.title}>
            Your orders
          </h1>
          {orders === null ? (
            <p className={styles.quiet}>Loading your orders</p>
          ) : orders.length === 0 ? (
            <p className={styles.quiet}>You have no orders yet.</p>
          ) : (
            <ul className={styles.orderList}>
              {orders.map((order) => (
                <li key={order.id} data-refunded={order.refunded || undefined}>
                  <div className={styles.orderHead}>
                    <strong>{order.item}</strong>
                    <span>{inr(order.price_inr)}</span>
                  </div>
                  <p className={styles.orderMeta}>
                    <span className={styles.state} data-state={order.refunded ? "refunded" : order.status}>
                      {status(order)}
                    </span>
                    {order.final_sale && <span className={styles.tag}>Final sale</span>}
                  </p>
                  <p className={styles.orderId}>Order {order.id}</p>
                  {!order.refunded && (
                    <button type="button" className={styles.secondary} onClick={() => ask(order)}>
                      Get help<span className={styles.srOnly}> with {order.item}</span>
                    </button>
                  )}
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className={styles.chat} aria-labelledby="chat">
          <div className={styles.chatHead}>
            <h2 id="chat">Ask the shop</h2>
            {talk && (
              <button type="button" className={styles.link} onClick={startOver} disabled={waiting !== null}>
                New conversation
              </button>
            )}
          </div>

          <ol className={styles.messages} aria-live="polite" aria-label="Conversation">
            {!talk && !waiting && (
              <li data-role="assistant">
                Hello {customer.name.split(" ")[0]}. Tell me which order needs help and what went wrong, and I&apos;ll
                check what the shop can do.
              </li>
            )}
            {talk?.messages.map((message, index) => (
              <li key={index} data-role={message.role}>
                <span className={styles.srOnly}>{message.role === "user" ? "You: " : "Shop: "}</span>
                {message.text}
              </li>
            ))}
            {thinking && (
              <>
                <li data-role="user">{waiting}</li>
                <li data-role="assistant" className={styles.pending}>
                  Checking your order
                </li>
              </>
            )}
          </ol>

          {proposal && (
            <div className={styles.offer} role="group" aria-labelledby="offer">
              <p id="offer" className={styles.offerAmount}>
                Refund {inr(proposal.amount_inr)} for {itemOf(proposal.order_id)}?
              </p>
              <p className={styles.quiet}>
                Nothing is refunded until you confirm. This offer ends at {clock(proposal.expires_at, false)}.
              </p>
              <div className={styles.offerActions}>
                <button
                  type="button"
                  className={styles.primary}
                  disabled={waiting !== null}
                  onClick={() => void answer(proposal, true)}
                >
                  {waiting === "confirm" ? "Confirming" : `Confirm refund of ${inr(proposal.amount_inr)}`}
                </button>
                <button
                  type="button"
                  className={styles.secondary}
                  disabled={waiting !== null}
                  onClick={() => void answer(proposal, false)}
                >
                  No thanks
                </button>
              </div>
            </div>
          )}

          {paid && (
            <div className={styles.receipt} role="status" data-testid="refund">
              <p className={styles.offerAmount}>
                {paid.refund.already_confirmed ? "Already refunded" : "Refund confirmed"}: {inr(paid.refund.amount_inr)}{" "}
                for {paid.item}
              </p>
              <p>
                Reference {paid.refund.refund_id.slice(0, 8)}. This is a demo, so no money moved.
              </p>
            </div>
          )}

          {talk?.person_asked && (
            <p className={styles.note} role="status">
              This needs a person to decide, so the assistant has passed it on.
            </p>
          )}

          {error && (
            <p className={styles.problem} role="alert">
              {error}
            </p>
          )}
          <div ref={end} />

          <form className={styles.write} onSubmit={(event) => void send(event)}>
            <label htmlFor="message" className={styles.srOnly}>
              Your message
            </label>
            <textarea
              id="message"
              ref={box}
              rows={2}
              value={text}
              maxLength={2000}
              placeholder="Which order, and what went wrong?"
              onChange={(event) => setText(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey) {
                  event.preventDefault();
                  event.currentTarget.form?.requestSubmit();
                }
              }}
            />
            <button type="submit" className={styles.primary} disabled={waiting !== null || !text.trim()}>
              Send
            </button>
          </form>
          <p className={styles.small}>
            The assistant can look up your orders and suggest a refund. The shop&apos;s rules decide, and only your
            confirmation issues one.
          </p>
        </section>
      </Glass>
    </main>
  );
}
