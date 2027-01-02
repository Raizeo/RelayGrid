import { Suspense } from "react";
import { EventsView } from "@/components/features/events-view";

export default function EventsPage() {
  return (
    <Suspense fallback={<p role="status">Loading events...</p>}>
      <EventsView />
    </Suspense>
  );
}
