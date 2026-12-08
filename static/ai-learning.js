(() => {
  const search = document.querySelector("[data-lesson-search]");
  const subjectFilter = document.querySelector("[data-subject-filter]");
  const pathFilter = document.querySelector("[data-path-filter]");
  const lessonCards = [...document.querySelectorAll("[data-lesson-card]")];
  const filterEmpty = document.querySelector("[data-filter-empty]");

  const applyFilters = () => {
    if (!lessonCards.length || !search || !subjectFilter || !pathFilter) return;
    const query = search.value.trim().toLocaleLowerCase();
    const subject = subjectFilter.value;
    const path = pathFilter.value;
    let visible = 0;
    lessonCards.forEach((card) => {
      const matches = card.dataset.search.includes(query)
        && (!subject || card.dataset.subject === subject)
        && (!path || card.dataset.path === path);
      card.hidden = !matches;
      if (matches) visible += 1;
    });
    if (filterEmpty) filterEmpty.hidden = visible !== 0;
  };

  [search, subjectFilter, pathFilter].forEach((control) => {
    if (control) control.addEventListener("input", applyFilters);
    if (control && control.tagName === "SELECT") {
      control.addEventListener("change", applyFilters);
    }
  });

  const form = document.querySelector("[data-quiz-form]");
  if (!form) return;

  form.addEventListener("submit", (event) => {
    const groups = [...form.querySelectorAll("fieldset")];
    const answers = groups.map((_, index) => {
      const selected = form.querySelector(`input[name="answer-${index}"]:checked`);
      return selected ? Number(selected.value) : null;
    });
    if (answers.some((answer) => answer === null || !Number.isInteger(answer))) {
      event.preventDefault();
      return;
    }
    form.querySelector('input[name="answers"]').value = JSON.stringify(answers);
  });
})();
