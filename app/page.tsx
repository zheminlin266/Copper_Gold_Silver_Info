import { WeeklyReportView } from "@/components/weekly-report";
import { SITE_JSON_LD } from "@/lib/site";
import { getWeeklyReport, getWeeklyStarts } from "@/lib/weekly-reports";

export default function HomePage() {
  const latest = getWeeklyReport(getWeeklyStarts()[0]);
  if (!latest) throw new Error("The homepage needs a published weekly report.");
  return (
    <>
      <WeeklyReportView isHome report={latest} />
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{ __html: JSON.stringify(SITE_JSON_LD).replaceAll("<", "\\u003c") }}
      />
    </>
  );
}
