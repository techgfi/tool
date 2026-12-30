"""Focused unit tests for first-party JSON-LD and HTML people extraction."""

import json
import unittest

import contact_enrichment as ce
import contact_matching as cm


class TestJsonLdPeopleExtraction(unittest.TestCase):
    def test_resolves_graph_id_refs_and_merges_founder_with_exec(self):
        data = {
            "@context": "https://schema.org",
            "@graph": [
                {
                    "@type": "Organization",
                    "@id": "https://acme.io/#org",
                    "name": "Acme",
                    "url": "https://acme.io",
                    "founder": [{"@id": "https://acme.io/#maya"}],
                    "employee": [{"@id": "https://acme.io/#rohan"}],
                },
                {
                    "@type": "Person",
                    "@id": "https://acme.io/#maya",
                    "name": "Dr. Maya Sen",
                    "jobTitle": ["Chief Executive Officer", "Co-Founder"],
                    "email": ["invalid@other.com", "maya@acme.io"],
                    "url": "https://www.linkedin.com/in/maya-sen",
                },
                {
                    "@type": "Person",
                    "@id": "https://acme.io/#rohan",
                    "givenName": "Rohan",
                    "familyName": "Kulkarni",
                    "jobTitle": "Director of Data Science",
                    "sameAs": "https://de.linkedin.com/in/rohan-kulkarni",
                },
            ],
        }
        html = f'<script type="application/ld+json">{json.dumps(data)}</script>'
        parsed = ce.parse_jsonld_and_meta(html, company_name="Acme", domain="acme.io")
        by_name = {p["name"]: p for p in parsed["people"]}

        self.assertEqual(set(by_name), {"Maya Sen", "Rohan Kulkarni"})
        maya = by_name["Maya Sen"]
        self.assertEqual(cm.role_category(maya["title"]), "founder")
        self.assertIn("Chief Executive Officer", maya["title"])
        self.assertEqual(maya["email"], "maya@acme.io")
        self.assertEqual(maya["linkedin_url"], "https://www.linkedin.com/in/maya-sen")

        rohan = by_name["Rohan Kulkarni"]
        self.assertEqual(rohan["title"], "Director of Data Science")
        self.assertTrue(cm.department_match(rohan["title"], ["Data"]))
        self.assertEqual(rohan["linkedin_url"], "https://www.linkedin.com/in/rohan-kulkarni")

    def test_walks_item_list_and_profile_page_main_entity(self):
        html = """
        <script type="application/ld+json">
        {
          "@context": "https://schema.org",
          "@type": "ItemList",
          "itemListElement": [
            {
              "@type": "ListItem",
              "item": {
                "@type": "Person",
                "name": "Priya Nair",
                "jobTitle": "VP of Supply Chain",
                "email": "priya@acme.io"
              }
            }
          ]
        }
        </script>
        <script type="application/ld+json">
        {
          "@context": "https://schema.org",
          "@type": "ProfilePage",
          "mainEntity": {
            "@type": "Person",
            "name": "Arjun Verma",
            "jobTitle": "Head of Software Engineering",
            "worksFor": {"@type": "Organization", "url": "https://acme.io"}
          }
        }
        </script>
        <script type="application/ld+json">
        {
          "@context": "https://schema.org",
          "@type": "ProfilePage",
          "mainEntity": {
            "@type": "Person",
            "name": "External Speaker",
            "jobTitle": "CEO",
            "worksFor": {"@type": "Organization", "url": "https://external.org"}
          }
        }
        </script>
        """
        parsed = ce.parse_jsonld_and_meta(html, company_name="Acme", domain="acme.io")
        names = {p["name"] for p in parsed["people"]}
        self.assertEqual(names, {"Priya Nair", "Arjun Verma"})

    def test_handles_unescaped_newlines_and_rejects_foreign_org_founder(self):
        html = '''
        <script type="application/ld+json">
        {
          "@type": "Organization",
          "url": "https://acme.io",
          "description": "Line one
Line two",
          "founder": {"@type": "Person", "name": "Neha Kapoor"}
        }
        </script>
        <script type="application/ld+json">
        {
          "@type": "Organization",
          "url": "https://other.io",
          "founder": {"@type": "Person", "name": "Wrong Owner"}
        }
        </script>
        '''
        parsed = ce.parse_jsonld_and_meta(html, company_name="Acme", domain="acme.io")
        self.assertEqual([p["name"] for p in parsed["people"]], ["Neha Kapoor"])
        self.assertEqual(parsed["people"][0]["title"], "Founder")


class TestSitePeopleExtraction(unittest.TestCase):
    def test_innermost_cards_prevent_neighbor_email_and_linkedin_leakage(self):
        html = """
        <div class="grid">
          <div class="card">
            <p>Alice Smith</p>
            <p>Co-Founder</p>
          </div>
          <div class="card">
            <p>Bob Jones</p>
            <p>CTO</p>
            <a href="//www.linkedin.com/in/bob-jones">LinkedIn</a>
            <a href="mailto:bob@acme.io">Email</a>
          </div>
        </div>
        """
        people = ce.extract_site_people(html, domain="acme.io", company_name="Acme")
        by_name = {p["name"]: p for p in people}
        self.assertEqual(set(by_name), {"Alice Smith", "Bob Jones"})
        self.assertIsNone(by_name["Alice Smith"]["email"])
        self.assertIsNone(by_name["Alice Smith"]["linkedin_url"])
        self.assertEqual(by_name["Bob Jones"]["email"], "bob@acme.io")
        self.assertEqual(by_name["Bob Jones"]["linkedin_url"], "https://www.linkedin.com/in/bob-jones")

    def test_rejoins_inline_spans_split_titles_and_dual_roles(self):
        html = """
        <section>
          <h2>Leadership</h2>
          <article class="member">
            <h3>Ananya Rao</h3>
            <p><span>VP</span> of <span>Software Engineering</span></p>
          </article>
          <article class="member">
            <h3>Karan Patel</h3>
            <p>Head of</p>
            <p>Product Management</p>
          </article>
          <article class="member">
            <h3>Meera Iyer</h3>
            <p>Co-Founder</p>
            <p>CTO</p>
          </article>
          <article class="member">
            <p class="eyebrow">Director of Supply Chain</p>
            <p class="name">Vikram Das</p>
          </article>
        </section>
        """
        people = ce.extract_site_people(html, domain="acme.io", company_name="Acme")
        by_name = {p["name"]: p for p in people}
        self.assertEqual(by_name["Ananya Rao"]["title"], "VP of Software Engineering")
        self.assertTrue(cm.department_match(by_name["Ananya Rao"]["title"], ["Engineering"]))
        self.assertEqual(by_name["Karan Patel"]["title"], "Head of Product Management")
        self.assertTrue(cm.department_match(by_name["Karan Patel"]["title"], ["Product"]))
        self.assertEqual(by_name["Meera Iyer"]["title"], "Co-Founder & CTO")
        self.assertEqual(cm.role_category(by_name["Meera Iyer"]["title"]), "founder")
        self.assertEqual(by_name["Vikram Das"]["title"], "Director of Supply Chain")
        self.assertTrue(cm.department_match(by_name["Vikram Das"]["title"], ["Supply Chain"]))

    def test_allows_concise_bios_but_rejects_excluded_sections_and_badges(self):
        long_bio = (
            "Priya previously built grid software for ten years and was a former engineer "
            "at several climate startups, serving as a mentor to university students."
        )
        html = f"""
        <section>
          <h2>Our Team</h2>
          <div class="card">
            <h3>Priya Nair</h3>
            <p>Head of Engineering</p>
            <p>{long_bio}</p>
            <a href="https://linkedin.com/in/priya-nair">LI</a>
          </div>
          <div class="card">
            <span class="badge">Advisor</span>
            <h3>Ravi Kumar</h3>
            <p>CTO</p>
          </div>
          <blockquote>
            <div class="card">
              <h3>Quote Author</h3>
              <p>VP of Sales</p>
            </div>
          </blockquote>
        </section>
        <section>
          <h2>Our Investors</h2>
          <div class="card">
            <h3>Sequoia Partner</h3>
            <p>Founder & CEO</p>
          </div>
          <div class="card">
            <h3>Nina Shah</h3>
            <p>Managing Director</p>
          </div>
        </section>
        <section>
          <h2>Advisory Board</h2>
          <div class="card">
            <h3>Omar Khan</h3>
            <p>Head of Product</p>
          </div>
        </section>
        <section>
          <h2>Testimonials</h2>
          <div class="card">
            <h3>Lisa Chen</h3>
            <p>Director of Operations</p>
          </div>
        </section>
        """
        people = ce.extract_site_people(html, domain="acme.io", company_name="Acme")
        self.assertEqual([p["name"] for p in people], ["Priya Nair"])
        self.assertEqual(people[0]["title"], "Head of Engineering")

    def test_definition_list_inline_roles_paren_and_founded_by(self):
        html = """
        <dl>
          <dt>Managing Director</dt>
          <dd>Dr. Lukas Weber <a href="mailto:lukas@acme.io">email</a></dd>
          <dt>Anna Schmidt</dt>
          <dd>Head of Marketing</dd>
        </dl>
        <p>Head of Engineering: Arjun Verma</p>
        <p>Founder - Sneha Gupta</p>
        <p>Ritu Malhotra (Director of Finance)</p>
        <p>Acme was co-founded by Kabir Mehta and Devika Rao in 2021.</p>
        <p>Acquired BetaCorp, founded by Wrong Founder in 2018.</p>
        <p>Former CTO: Old Leader</p>
        <p>Founder &amp; CEO at Sequoia: External Boss</p>
        <p>Group HR Director, Volex</p>
        """
        people = ce.extract_site_people(html, domain="acme.io", company_name="Acme")
        by_name = {p["name"]: p for p in people}
        self.assertEqual(by_name["Lukas Weber"]["email"], "lukas@acme.io")
        self.assertEqual(by_name["Anna Schmidt"]["title"], "Head of Marketing")
        self.assertEqual(by_name["Arjun Verma"]["title"], "Head of Engineering")
        self.assertEqual(by_name["Sneha Gupta"]["title"], "Founder")
        self.assertEqual(by_name["Ritu Malhotra"]["title"], "Director of Finance")
        self.assertEqual(by_name["Kabir Mehta"]["title"], "Founder")
        self.assertEqual(by_name["Devika Rao"]["title"], "Founder")
        for excluded in ("Wrong Founder", "Old Leader", "External Boss"):
            self.assertNotIn(excluded, by_name)

    def test_footer_impressum_kept_while_foreign_titles_rejected(self):
        html = """
        <footer>
          <p>Geschäftsführer: Max Mustermann</p>
          <p>© 2026 Acme GmbH</p>
        </footer>
        <div class="card">
          <h3>Tara Singh</h3>
          <p>Director of Product at OtherCorp</p>
        </div>
        <div class="card">
          <h3>Sam Lee</h3>
          <p>FOUNDER, STARLIT GROUP</p>
        </div>
        """
        people = ce.extract_site_people(html, domain="acme.de", company_name="Acme GmbH")
        self.assertEqual([p["name"] for p in people], ["Max Mustermann"])


if __name__ == "__main__":
    unittest.main()
