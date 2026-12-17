# Drill: Gradient descent #1
Source: written for this pack   Time allowed: 8 minutes   Marks: 6

## QUESTION
Loss L(w) = (w + 1)^2. Start at w = 2 with learning rate eta = 0.25. Compute one gradient descent update, and state whether the loss increased or decreased.

Given values: L(w) = (w + 1)^2, w_old = 2, eta = 0.25
You must compute: gradient at w_old, w_new, loss before, loss after.

## SOLUTION
Step 1. Differentiate: dL/dw = 2(w + 1). [1 mark]
Step 2. Gradient at w_old = 2: 2(2 + 1) = 6. [1 mark]
Step 3. Update: w_new = 2 - 0.25 * 6 = 2 - 1.5 = 0.5. [2 marks]
Step 4. Loss before: (2 + 1)^2 = 9. Loss after: (0.5 + 1)^2 = 2.25. [1 mark]
Step 5. Loss decreased from 9 to 2.25, as expected for this step size. [1 mark]
Answer: w_new = 0.5, loss decreased.

## Marking example
Score: 5 / 6. First wrong line: none in method, arithmetic slip in step 4 first attempt. Rule: recompute squares at the end before writing the conclusion.
