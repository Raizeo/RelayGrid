
import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "RelayGrid — Webhook Infrastructure",
  description:
    "Monitor, inspect and manage reliable webhook event delivery with RelayGrid.",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
