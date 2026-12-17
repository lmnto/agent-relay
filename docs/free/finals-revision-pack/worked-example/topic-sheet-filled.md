# Topic sheet: Gradient descent, one update step
Course: EXAMPLE Machine Learning   Lecture(s): 4   Triage: Deep   Past paper frequency: 3 of 3 papers

## Key concept in plain words
Gradient descent lowers a loss by stepping in the opposite direction of the slope. The learning rate sets the step size. Too small and progress is slow. Too large and you overshoot and the loss can grow.

## General equation in words
New parameter equals old parameter minus learning rate times gradient of the loss at the old parameter.

## Equation in symbols
w_new = w_old - eta * dL/dw, where w is the parameter, eta is the learning rate, and dL/dw is the gradient. For a vector w with n parameters, w is n by 1, the gradient is n by 1, and eta is a scalar.

## One worked example
Given: L(w) = (w - 3)^2, w_old = 0, eta = 0.1
Computed: gradient at w_old, then w_new, then loss before and after.
Step 1. Differentiate: dL/dw = 2(w - 3).
Step 2. Gradient at w_old = 0: 2(0 - 3) = -6.
Step 3. Update: w_new = 0 - 0.1 * (-6) = 0.6.
Step 4. Loss before: (0 - 3)^2 = 9. Loss after: (0.6 - 3)^2 = 5.76. Loss went down, so the step direction is correct.
Answer: w_new = 0.6, loss falls from 9 to 5.76.

## Traps on this topic
- Sign error: adding the gradient instead of subtracting it. Check: loss after should be lower for a small step.
- Forgetting the factor 2 from differentiating a square. Check: write the derivative on its own line.
- Using the updated w inside the same step gradient. Check: gradient always uses w_old.

## Exam checklist for this topic
- [ ] Derivative written on its own line
- [ ] Gradient evaluated at w_old, not w_new
- [ ] Minus sign in the update
- [ ] Loss before and after compared as a sanity check

## My past errors on this topic
- 2026-01-01: dropped the minus sign. Rule: circle every minus sign when copying.
