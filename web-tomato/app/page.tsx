import styles from "./page.module.scss";
import { StatusBoard } from "./status-board";

export default function StatusPage() {
  return (
    <main className={styles.page}>
      <StatusBoard />
    </main>
  );
}
