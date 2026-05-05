# KA6G ADR-0001: Adoption of MkDocs and Hub-and-Spoke Architecture for Project Documentation

**Status**: Accepted

**Date**: 2026-05-05 

**Decision-Makers**: Kauan Miranda Tavares (WP1 Member) 

**Consulted**: Cleverson Nahum (WP1 Lead) 

**Informed**: NexTwins WP1 Team

## **Context and Problem Statement**

The KA6G project operates at the intersection of academic exploration and production-grade engineering, which has led to a growing disparity where technical milestones are achieved but documentation remains insufficient. This documentation debt creates critical vulnerabilities, including knowledge silos where logic exists only in code or a student's memory, operational inefficiency requiring future students to "reverse engineer" past implementations, and circular discussions that waste cognitive energy. How can we establish a highly reproducible research environment and treat documentation as a permanent, searchable asset rather than a post-project chore?

## **Decision Drivers**

* The need to eliminate knowledge silos and ensure that months of work are not lost when a team member leaves or pivots to a new task.
* The requirement to institutionalize a "Docs-as-Code" culture where every technical advancement is accompanied by its corresponding intellectual artifact.
* The necessity to bridge the central project tracking repository (the "admin" repository) with the actual development repositories.

## **Considered Options**

* Option 1: Decentralized and manual documentation (maintaining separate wikis or simple READMEs in each repository without a unified portal).
* Option 2: A "Hub-and-Spoke" information architecture utilizing MkDocs and the <kbd>mkdocs-multirepo-plugin</kbd>.

## **Decision Outcome**

Chosen option: "Option 2: A 'Hub-and-Spoke' information architecture utilizing MkDocs and the <kbd>mkdocs-multirepo-plugin</kbd>", because it establishes <kbd>wp1-docs</kbd> as the central Hub (the "Brain") to handle high-level architecture and global standards, while allowing the development repositories (the Spokes or "Muscle") to host their own component-specific technical knowledge.

### **Consequences**

* Good, because it ensures information remains close to the code it describes in the development repositories.
* Good, because it formalizes the lifecycle of every activity, enforcing that documentation (ADRs, Runbooks, Post-mortems) is a primary deliverable finalized during the "Documenting" and "Doc-Review" stages before an issue can be marked as "Done".
* Good, because it allows the project to maintain a unified portal using the <kbd>mkdocs-multirepo-plugin</kbd> while keeping code and documentation tied to the same logical unit of work within the issue branch.
* Bad, because it introduces a more complex local validation and testing workflow for developers, as the multirepo plugin relies on Git and cannot see uncommitted or untracked files.

## **Pros and Cons of the Options**

### **Option 1: Decentralized and manual documentation**

* Good, because it requires zero additional tooling or CI/CD configuration for the development team.
* Bad, because it perpetuates knowledge silos and makes it difficult to maintain a unified "Source of Knowledge" across the entire testbed.
* Bad, because it does not enforce a rigorous documentation standard alongside technical advancements.

### **Option 2: A "Hub-and-Spoke" information architecture utilizing MkDocs and the mkdocs-multirepo-plugin**

* Good, because the central Hub ( <kbd>wp1-docs</kbd>) unifies global project standards, onboarding, and overall testbed scenarios.
* Good, because the Spokes ( <kbd>dev-repo/docs/</kbd>) host component-specific Runbooks, ADRs, and research blogs directly alongside the implementation, maintaining an atomic Git history.
* Neutral, because it requires strict adherence to a specific status workflow ( <kbd>Documenting</kbd> → <kbd>Doc-Review</kbd> → <kbd>Done</kbd>) before code can be merged to the main branch.
* Bad, because testing documentation locally requires temporarily modifying the <kbd>wp1-docs/mkdocs.yml</kbd> file to point to local repositories ( <kbd>file://</kbd>) and remembering to revert these changes before the final merge to avoid breaking the CI/CD pipeline.

## **More Information**

This decision establishes the foundation for solving the project's documentation debt. Moving forward, every new development task must dedicate 20% of its time to documenting a past related component, and the "1-in-1-out" rule will be enforced to synchronize past implementations with present documentation standards.

## **References**

**Originating Issue:** admin#51 - [Define the standards and strategy for WP1 documentation](https://gitlab.lasse.ufpa.br/nextwins/wp1/admin/-/issues/51)