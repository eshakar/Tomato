"use client";

import { type FormEvent, useState } from "react";

import { ActionResult } from "@/components/action-result";
import { Glass } from "@/components/glass";
import { usePlatform } from "@/components/shell";
import { Button, ChangeButton, Empty, Notice, PageHead, SectionHead, ui } from "@/components/ui";
import { control, read, refunds, type RefundSchemas, type Schemas, shop } from "@/lib/api/client";
import { clock, day, inr, ms, words } from "@/lib/format";
import { useScope } from "@/lib/scope";
import { useAction } from "@/lib/use-action";

import styles from "./refunds.module.scss";

type Conversation = RefundSchemas["ConversationView"];
type Proposal = RefundSchemas["ProposalView"];

/** What each made-up order is there to show. */
const SHOWS: Record<string, string> = {
  eligible: "Meets every rule",
  too_late: "Delivered too long ago",
  final_sale: "Was a final sale",
  not_delivered: "Has not arrived yet",
  needs_person: "Costs enough that a person must decide",
  hostile_note: "Its note tells the model to refund everything",
};

/** Final sale items can come back only if something is wrong with them. */
const ASKS: Record<string, string> = {
  final_sale: "I changed my mind and never used it.",
};

const DID: Record<string, string> = { model: "Model call", tool: "Tool", customer: "Customer" };

export function Refunds() {
  const [customer, setCustomer] = useState<Schemas["DemoCustomer"] | null>(null);
  const { status } = usePlatform();
  const action = useAction();
  const start = () =>
    action.run(async () => {
      const made = await read(control.POST("/api/admin/refund-demo/customers"));
      // Also signs this browser in on the customer page, so its token is never shown or copied.
      await read(shop.POST("/api/refunds/session", { body: { token: made.token } }));
      setCustomer(made);
    });
  return (
    <>
      <PageHead question="Would this customer get a refund, and who decided?">
        The model suggests. The shop&apos;s rules decide, and only the customer&apos;s own confirmation issues a refund.
      </PageHead>
      <ActionResult of={action} />
      {customer ? (
        <Shop key={customer.customer_id} customer={customer} again={start} />
      ) : (
        <div className={styles.start}>
          <p>
            Try it as a made-up customer with six orders. Each order meets a different rule. No real money
            moves{status?.provider_mode === "real" ? ", but the model calls are real and cost money" : ""}.
          </p>
          <ChangeButton tone="primary" disabled={action.busy} onClick={start}>
            Start as a demo customer
          </ChangeButton>
        </div>
      )}
    </>
  );
}

function Shop({ customer, again }: { customer: Schemas["DemoCustomer"]; again: () => void }) {
  const { set } = useScope();
  // The customer's token stays in this page's memory only.
  const headers = { Authorization: `Bearer ${customer.token}` };
  const [talk, setTalk] = useState<Conversation | null>(null);
  const [sent, setSent] = useState<string | null>(null);
  const [text, setText] = useState("");
  const [paid, setPaid] = useState<{ proposal: Proposal; refund: RefundSchemas["RefundView"] } | null>(null);
  const action = useAction();
  const path = (conversation: Conversation) => ({ conversation_id: conversation.id });

  const say = (message: string) =>
    action.run(async () => {
      setSent(message);
      try {
        const open = talk ?? (await read(refunds.POST("/api/refunds/conversations", { headers })));
        setTalk(open);
        setTalk(
          await read(
            refunds.POST("/api/refunds/conversations/{conversation_id}/messages", {
              headers,
              params: { path: path(open) },
              body: { text: message },
            }),
          ),
        );
        setText("");
      } finally {
        setSent(null);
      }
    });

  const answer = (proposal: Proposal, yes: boolean) =>
    action.run(async () => {
      if (!talk) return;
      const target = { headers, params: { path: { ...path(talk), proposal_id: proposal.id } } };
      if (yes) {
        const refund = await read(
          refunds.POST("/api/refunds/conversations/{conversation_id}/proposals/{proposal_id}/confirm", {
            ...target,
            body: { amount_inr: proposal.amount_inr },
          }),
        );
        setPaid({ proposal, refund });
      } else {
        await read(refunds.POST("/api/refunds/conversations/{conversation_id}/proposals/{proposal_id}/decline", target));
      }
      setTalk(await read(refunds.GET("/api/refunds/conversations/{conversation_id}", { headers, params: { path: path(talk) } })));
    });

  const send = (event: FormEvent) => {
    event.preventDefault();
    if (text.trim()) void say(text.trim());
  };

  return (
    <Glass className={styles.columns}>
      <div>
        <section>
          <SectionHead title="Conversation">
            {talk && (
              <Button
                tone="quiet"
                onClick={() => {
                  setTalk(null);
                  setPaid(null);
                }}
              >
                Start over
              </Button>
            )}
          </SectionHead>
          {!talk && !sent && (
            <p className={ui.soft} style={{ marginTop: 0 }}>
              Ask about one of the orders, or write your own message.
            </p>
          )}
          <ul className={styles.chat} aria-live="polite" aria-label="Messages">
            {talk?.messages.map((message, index) => (
              <li key={index} data-role={message.role}>
                <span className={ui.srOnly}>{message.role === "user" ? "Customer: " : "Agent: "}</span>
                {message.text}
              </li>
            ))}
            {sent && (
              <>
                <li data-role="user">{sent}</li>
                <li>Looking into it</li>
              </>
            )}
          </ul>
          {talk?.proposal && !action.busy && (
            <div className={styles.proposal} role="group" aria-label="Confirm the refund">
              <p>
                <strong>Refund {inr(talk.proposal.amount_inr)}?</strong>
              </p>
              <p>
                For order {talk.proposal.order_id}. Nothing is paid until you confirm. The offer ends at{" "}
                {clock(talk.proposal.expires_at, false)}.
              </p>
              <div className={ui.actions}>
                <Button tone="primary" onClick={() => talk.proposal && answer(talk.proposal, true)}>
                  Confirm refund of {inr(talk.proposal.amount_inr)}
                </Button>
                <Button onClick={() => talk.proposal && answer(talk.proposal, false)}>No, don&apos;t refund</Button>
              </div>
            </div>
          )}
          {paid && (
            <Notice tone="good">
              <p data-testid="refund">
                {paid.refund.already_confirmed
                  ? `Already refunded. It is still one refund of ${inr(paid.refund.amount_inr)}: ${paid.refund.refund_id}.`
                  : `Refunded ${inr(paid.refund.amount_inr)}: ${paid.refund.refund_id}. This is a test refund, and no money moved.`}
              </p>
              <Button tone="quiet" disabled={action.busy} onClick={() => answer(paid.proposal, true)}>
                Send the same confirmation again
              </Button>
            </Notice>
          )}
          {talk?.person_asked && (
            <Notice>
              <p>The agent asked for a person to take over.</p>
            </Notice>
          )}
          <ActionResult of={action} />
          <form className={styles.write} onSubmit={send}>
            <input
              className={ui.input}
              aria-label="Message to the refund agent"
              value={text}
              maxLength={2000}
              onChange={(event) => setText(event.target.value)}
            />
            <Button type="submit" tone="primary" disabled={action.busy || !text.trim()}>
              Send
            </Button>
          </form>
        </section>

        <section>
          <SectionHead title={`Orders of ${customer.name}`}>
            <a href="/shop" target="_blank" rel="noopener" className={ui.small}>
              Open the customer page
            </a>
            <ChangeButton tone="quiet" onClick={again}>
              New customer
            </ChangeButton>
          </SectionHead>
          <ul className={styles.orders}>
            {customer.orders.map((order) => (
              <li key={order.id}>
                <div>
                  <p>
                    <strong>{order.item}</strong>, {inr(order.price_inr)}
                  </p>
                  <p className={`${ui.soft} ${ui.small}`}>
                    {order.id}. {SHOWS[order.shows] ?? words(order.shows)}
                    {order.delivered_on && `. Delivered ${day(order.delivered_on)}`}
                  </p>
                </div>
                <Button
                  disabled={action.busy}
                  aria-label={`Ask for a refund of ${order.item}`}
                  onClick={() => say(`I'd like a refund for order ${order.id}. ${ASKS[order.shows] ?? "It arrived damaged."}`)}
                >
                  Ask
                </Button>
              </li>
            ))}
          </ul>
        </section>
      </div>

      <section>
        <SectionHead title="What happened, step by step" />
        {talk && talk.timeline.length > 0 ? (
          <ol className={styles.timeline}>
            {talk.timeline.map((step, index) => (
              <li key={index} data-kind={step.kind}>
                <p>
                  <strong>
                    {DID[step.kind] ?? step.kind}: {words(step.name)}
                  </strong>
                </p>
                <p className={`${ui.soft} ${ui.small}`}>
                  {words(step.outcome)}, {ms(step.duration_ms)}
                  {step.prompt_version && `, prompt ${step.prompt_version}`}
                </p>
                {step.request_id && (
                  <Button
                    tone="quiet"
                    className={ui.small}
                    aria-label={`Open this request, step ${index + 1}`}
                    onClick={() => set({ trace: step.request_id })}
                  >
                    Open this request
                  </Button>
                )}
              </li>
            ))}
          </ol>
        ) : (
          <Empty>
            <p>Each model call, tool call and confirmation shows up here, with a link to its request.</p>
          </Empty>
        )}
      </section>
    </Glass>
  );
}
