"use client";

import { motion } from "framer-motion";
import { type ReactNode, useId, useLayoutEffect, useRef } from "react";

import styles from "./drawer.module.scss";
import { Button } from "./ui";

/**
 * A modal panel. The browser's own dialog keeps the focus inside, closes on Escape, hides the page
 * from screen readers and gives the focus back. Framer Motion moves the panel, also on the way out
 * when AnimatePresence is around it.
 */
export function Drawer({
  title,
  as = "drawer",
  onClose,
  closeLabel = "Close",
  children,
}: {
  title: string;
  as?: "drawer" | "box";
  onClose: () => void;
  closeLabel?: string;
  children: ReactNode;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const id = useId();

  useLayoutEffect(() => {
    const element = dialog.current;
    if (element && !element.open) element.showModal();
    return () => element?.close();
  }, []);

  const away = as === "drawer" ? { opacity: 0, x: 48 } : { opacity: 0, y: 12 };
  return (
    <dialog
      ref={dialog}
      className={styles.dialog}
      data-as={as}
      aria-labelledby={id}
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
      onClick={(event) => {
        if (event.target === dialog.current) onClose();
      }}
    >
      <motion.div
        className={styles.panel}
        initial={away}
        animate={{ opacity: 1, x: 0, y: 0 }}
        exit={away}
        transition={{ duration: 0.2, ease: "easeOut" }}
      >
        <div className={styles.top}>
          <h2 id={id}>{title}</h2>
          <Button onClick={onClose}>{closeLabel}</Button>
        </div>
        {children}
      </motion.div>
    </dialog>
  );
}
