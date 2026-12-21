import type { Metadata } from "next";

import styles from "./page.module.scss";
import { StatusBoard } from "./status-board";

export const metadata: Metadata = { title: "Status" };

export default function StatusPage() {
  return (
    <main className={styles.page}>
      <StatusBoard />
    </main>
  );
}
