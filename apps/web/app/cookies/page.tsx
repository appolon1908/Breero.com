import type { Metadata } from "next";
import Link from "next/link";
import { LegalPage } from "@/components/marketing/LegalPage";

export const metadata: Metadata = {title:"Cookies",description:"How BREERO uses cookies and similar tools.",alternates:{canonical:"/cookies"}};

export default function Page() {
  return <LegalPage title="Cookie information" updated="11 December 2026" version="2026.12.11"><p>Choose which optional tools BREERO may use in this browser. Essential tools always stay on. Last updated December 11, 2026.</p><h2>Essential</h2><p>Always on. Keep the site working and secure: page delivery and security (Cloudflare), request forms and booking calendars (GoHighLevel), Google Tag Manager, and remembering your choices on this page.</p><h2>Analytics</h2><p>Off until you allow it. Helps us count visits and see which pages and forms work, using Google tools set up through Google Tag Manager.</p><h2>Marketing</h2><p>Off until you allow it. Lets the Meta Pixel and Google Ads tags measure our ads and show BREERO ads on Facebook, Instagram and Google. Turning this on may count as &quot;sharing&quot; for targeted advertising under some state laws.</p><h2>Your choices</h2><ul><li>Our tags start with analytics and advertising denied and follow the choice you save here.</li><li>Embedded GoHighLevel forms and calendars may set cookies they need to submit your request.</li><li>You can change your choice at any time on this page, or clear cookies in your browser settings. You can also manage ads in your Meta and Google ad settings.</li><li>To ask us not to sell or share your information, email support@breero.com. See our Privacy Policy for details.</li></ul><p><Link href="/cookie-preferences">Manage your cookie preferences</Link>.</p></LegalPage>;
}
