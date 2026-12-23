(() => {
  const roleSelect = document.getElementById('id_role');
  if (!roleSelect) return;
  const contractorFields = [...document.querySelectorAll('[data-contractor-field]')];
  const companyInput = document.getElementById('id_company_name');
  function syncContractorFields() {
    const isContractor = roleSelect.value === 'contractor';
    for (const wrapper of contractorFields) {
      const hasErrors = Boolean(wrapper.querySelector('.errorlist'));
      wrapper.hidden = !isContractor && !hasErrors;
    }
    if (companyInput) companyInput.required = isContractor;
  }
  roleSelect.addEventListener('change', syncContractorFields);
  syncContractorFields();
})();
