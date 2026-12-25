/** @vitest-environment jsdom */
import { render, screen, within } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { describe, it, expect } from "vitest";
import Header from "./page";

describe("Header navigation", () => {
  it("displays links to the portfolio sections", () => {
    render(<Header />);
    const nav = screen.getByRole("navigation");
    const navScope = within(nav);
    const sections = ["Experience", "Skills", "Hackathons", "Projects", "Contact"];
    sections.forEach((section) => {
      const el = navScope.getByText(section);
      expect(el).toBeInTheDocument();
      expect(el.closest("a, button")).not.toBeNull();
    });
  });
});
