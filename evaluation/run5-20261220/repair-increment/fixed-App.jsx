import { useState } from "react";

export default function App() {
  const [count, setCount] = useState(0);

  return (
    <main>
      <p>Count: {count}</p>
      <button onClick={() => setCount(count + 1)} type="button">
        Increment
      </button>
    </main>
  );
}
