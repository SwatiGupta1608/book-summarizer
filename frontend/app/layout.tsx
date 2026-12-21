import type { Metadata } from "next";
import { Fraunces, Inter } from "next/font/google";
import ErrorReporter from "./ErrorReporter";
import Navbar from "./components/Navbar";
import "./globals.css";

// Fonts are downloaded at build time and self-hosted by Next.js.
const inter = Inter({ subsets: ["latin"], variable: "--font-inter" });
const fraunces = Fraunces({ subsets: ["latin"], variable: "--font-fraunces" });

export const metadata: Metadata = {
  title: "Book Summarizer",
  description: "Upload a book, get a 100-word summary, ask questions about it.",
};

export default function RootLayout({ children }: LayoutProps<"/">) {
  return (
    <html lang="en" className={`${inter.variable} ${fraunces.variable}`}>
      <body className="min-h-screen bg-stone-50 font-sans text-stone-900 antialiased">
        <ErrorReporter />
        <Navbar />
        {children}
      </body>
    </html>
  );
}
